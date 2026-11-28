# convcheck — 采集进程转换前后离线验证器

两个版本的采集进程对同一字段的默认行为可能不同,部分实例要到下一次轮询才加载新版。
`convcheck` 读取一份声明式 spec(新旧实例 + 字段映射 + 规则),对每个实例做**同配置下
旧版 vs 新版**的确定性回放,产出:

- 可回放的转换前后逐轮 payload 与告警输出(JSON / Markdown);
- 每条规则**告警是否还能比较**的结论,以及窗口内真正发生翻转的实例;
- 字段**只是换名**时的映射表(旧 wire → 新 wire → 配置应写哪个键);
- **默认值变了但没有显式配置**的字段单独成节报告,并区分“只写了旧键 / 只写了新键 / 从未配置”。

全程离线、无时钟、无随机:同一 spec 永远得到逐字节相同的 JSON,可直接做 golden 回归。

## 快速开始

```bash
# 主示例:5 个实例,含换名、改默认值、轮询滞后、回滚风险
python3 -m convcheck examples/collector_upgrade.json                     # Markdown 报告
python3 -m convcheck examples/collector_upgrade.json --format text       # 终端摘要
python3 -m convcheck examples/collector_upgrade.json --format json       # 机器可读 / 回放用

# golden 比对:干净时退出 0,有差异时退出 1 并逐条打印
python3 -m convcheck examples/collector_upgrade.json \
         --expected examples/collector_upgrade.expected.json --format text

# 只换名的干净场景:结论应为“换名后可映射比较”
python3 -m convcheck examples/rename_only.json --format text
```

`python3 -m convcheck --help` 查看全部参数;`-o FILE` 可写文件,spec 路径写 `-` 从 stdin 读。

## 输入格式

```jsonc
{
  "old_version": "collector-1.14",
  "new_version": "collector-2.0",
  "polls": 5,                       // 验证窗口轮数,轮询从 1 计数
  "fields": [
    {
      "key": "request_timeout",     // 工具内部的规范名,用于两版对齐
      "type": "integer",            // integer | number | string | boolean
      "old": {"wire": "timeout",       "default": 10},
      "new": {"wire": "request_timeout","default": 5},
      "note": "换名,同时收紧默认超时"
    }
  ],
  "instances": [
    {
      "id": "A",
      "start": "old",               // old | new;new 实例 switch_poll 只能为 1
      "switch_poll": 3,             // 从第几轮起运行新版(轮询滞后)
      "config": {"timeout": 12}     // 键是采集进程接受的 wire 名
    }
  ],
  "rules": [
    {"id": "timeout_high", "field": "request_timeout",
     "op": ">=", "threshold": 8, "severity": "error"}
  ]
}
```

要点:

- **每个字段的 `old`/`new` 都必须显式写 `default`(可为 `null`)**。这是刻意设计:
  不写默认值就无法判断“未配置时会发生什么”。
- `config` 的键是 **wire 名**(采集进程真正接受的字符串),不是规范名 `key`。
  因此“用旧键配置的实例在新版下被忽略并回落默认值”能被如实建模。
- 一个字段允许同时出现旧键与新键(迁移期双写);若两者取值不同会给出警告
  (`dual_write_mismatch`),因为切换瞬间行为会跳变。
- 规则 `field` 引用规范名;阈值类型必须与字段类型兼容(数值字段不接受字符串阈值,
  字符串字段不接受 `>`/`<` 等数值比较)。
- 重复的 JSON 键、无法消歧的 wire 名、未知配置键(会附拼写建议)都会作为**错误**拒绝。

## 判定语义

**告警可比性**(每条规则一个结论):

| 结论 | 含义 |
| --- | --- |
| `可比` | 窗口内没有实例在切换时改变判定,字段未换名 |
| `换名后可映射比较` | 未发生翻转,但字段换名;比较前需按规范名对齐两侧输出 |
| `不可比` | 至少一个实例在窗口内**旧→新**发生了判定翻转 |
| `无法判断` | 窗口内没有任何实例真正切换到新版 |

起点即新版的实例不会产生“旧→新”观测,其与旧版模拟的差异被**单独列为回滚风险**,
不计入“不可比”结论。

**默认值变化报告**只针对“切换后真的会落到新默认值”的字段:即存在至少一个实例
没有写新版 wire 名。报告内进一步区分:

- 只写了旧键(切换后旧键被忽略 → 落到新版默认值);
- 从未配置该字段;
- 只写了新键(本身不受影响,但**回滚**到旧版时会落到旧版默认值)。

**字段映射表**对每个字段给出 旧 wire / 新 wire / 默认值是否变化 / 配置应写哪个键,
并对换名字段单独给出“旧版读取列 ↔ 新版读取列”的对齐关系。

## 输出

- `--format markdown`(默认):完整报告,含逐实例逐轮 payload、告警状态、字段差异、换名映射。
- `--format json`:结构化结果(issues / mappings / rule_verdicts / default_changes /
  config_keys / instances),用于归档或 golden 比对。
- `--format text`:终端摘要。

`--expected FILE` 的格式为 `{实例 id: {轮询序号: {"payload": {...}, "alerts": {...}}}}`;
轮询条目里可加 `"exact": false`,则只比对列出的键而不是严格集合相等。

## 退出码

| 码 | 含义 |
| --- | --- |
| 0 | spec 有效且回放成功;若给了 `--expected`,golden 完全一致 |
| 1 | golden 比对存在差异(差异逐条打印) |
| 2 | spec 无法解析或校验未通过(错误逐条打印到 stderr) |

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖:结构校验(缺默认值 / 歧义 wire / 未知键 / 类型不匹配 / 重复 JSON 键)、
换名后旧键被忽略、纯换名可映射、窗口内翻转与新版起点区分、默认值变化分组、
双写冲突、golden 命中与篡改检测、CLI 的 0/1/2 退出码、回放的确定性。
