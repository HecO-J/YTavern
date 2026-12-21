# 从空目录到可以安装的角色

工坊是一个在本机运行的命令行工具。即使没有接入对话服务，也能核对导入数据、背景检索、提示词和角色文件。它不会自动判定资料真伪、把整本小说塞进角色卡或调用付费服务。

## 栖林练习

想先学会看检查结果时，从项目根目录运行[练习脚本](../scripts/lesson.py)。它会自己创建和清理独立的临时副本，只使用模板静态图。没有安装本机向量模型也能跑。已有模型可在命令末尾加 `--hybrid` 对照两种检索。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 .\.agents\skills\recreate-character\scripts\lesson.py
```

1. 比较[来源登记](../assets/qilin/sources.jsonl)、[原始字幕](../assets/qilin/forest.srt)和[核实笔记](../assets/qilin/notes.jsonl)。七段字幕归纳出十二条观察。邻居说栖林开店，她自己明确否认。若将邻居的说法当作事实依据，工坊应拒绝建包。
2. 对照[角色卡](../assets/qilin/card.json)、[背景记忆](../assets/qilin/memories.jsonl)和[世界书](../assets/qilin/world_info.json)。看错伞柄后怎样改口属于说话方式，蓝伞绣鹤属于物件细节，出摊从周三改到周六属于有先后关系的经历。
3. 在[题库](../assets/qilin/checks.jsonl)定位 `today_alt`。去掉“哪天出摊”后，短问句在全文检索中漏掉，向量检索仍可能找到。先核对 `query_terms`、`blocked` 和 `seeds`，再决定是否补真实问法。
4. 若已命中 `today` 却把日期错写成周五，`contains` 应报错。回到原话修正文案，保留 `old` 和 `today` 的时间关系。看 `both` 能否同时回答过去和现在，再检查单问当前时是否只出现周六。

第 2 至 4 步的报错是脚本安排的反例。最后应看到 26/26、建包与试装一致、重复安装被拒绝。退出码非零才表示练习未完成。换成自己的角色时从新工作区开始。

## 1　选工作区

在根目录打开新 PowerShell。下方路径仅作示例，选择私有、不会被公开同步的位置。首次使用先按[入口](../SKILL.md)跑示例。Windows PowerShell 5.1 读取中文文件指定 `-Encoding UTF8`。用 Python 写 JSON 建议 `encoding="utf-8"`、`ensure_ascii=False`。PowerShell 生成深层 JSON 时加 `ConvertTo-Json -Depth 30`。

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$private = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'YTavern-Workshop'
$id = 'yunzhou_01'
$work = Join-Path $private $id
$role = Join-Path $work "role\$id"
& $py -B -X utf8 -m tools.character_lab profile
& $py -B -X utf8 -m tools.character_lab init --work $work --id $id --name '云舟'
if ($LASTEXITCODE) { throw '初始化失败，检查工作目录和 ID' }
```

`profile` 显示本次安装会使用的用户资料目录。服务由另一个终端启动，或使用过自定义目录时，先核对它与正在运行的实例一致。已有工作区直接设置变量并读取文件，不再执行 `init`。ID 用小写英文开头，后面可加数字、下划线和短横线，总长至多 48，避开 Windows 设备名、内置包和旧档案 ID。建议至少两位，以便将来用作插件名。

## 2　认识目录

```text
工作区/
  project.json                    角色 ID
  inputs/                         允许使用的本地素材副本
  sources.jsonl                   原件、使用依据和分组
  notes.jsonl                     带出处的私人观察
  memories.jsonl                  准备放入角色背景的事实
  checks.jsonl                    想让工具实际验证的情境
  assets.jsonl                    额外媒体的逐文件白名单
  clips.jsonl                     人工核听后的起止时间和逐字稿
  role/yunzhou_01/
    pack.json                     包名、昵称、默认选项和相对路径
    card.json                     角色卡，写入 data 下的字段
    world_info.json               外置世界书，初始为空
    themes/                       头像、立绘、主题清单
    emotions/emotion_presets.json 情绪与参考音
```

JSONL 每行一个独立对象，允许空行，不加外围方括号和行尾逗号。每张表中的 `id` 唯一，规则同角色 ID。正文和路径可用中文。下面是**最小可跑练习**，来自原创的渡船故事。真实项目把它整组替换。不要混用示例与真实事实。

## 3　手工走一遍

在 `sources.jsonl` 登记来源。`origin` 标识完整原场次，`locator` 指向可找回的副本。`basis` 简记实际获准的范围或凭据编号。`build` 可选 `persona`、`visual`、`voice_train`，`reference` 只接受 `voice_ref`，`holdout` 只接受 `test`。不明确的材料先放空用途数组。

```jsonl
{"id":"novel","origin":"draft_a","locator":"自写渡船故事第一章","basis":"作者本人原创设定","split":"build","uses":["persona"]}
{"id":"sealed","origin":"draft_b","locator":"另一章独立场景","basis":"作者本人设计的测试","split":"holdout","uses":["test"]}
```

有已登记的字幕时可另行执行以下命令。没有文件的练习跳过此段。`--file` 相对 `inputs/`。目标必须是新文件。输出永远是 `inference + pending`，按 [选材规则](sources.md)逐行复核后把有效项写入 `notes.jsonl`。留出题单独放，避免提前泄题。

```powershell
& $py -B -X utf8 -m tools.character_lab ingest --work $work --source novel --file 'ep01.srt' --out "$work\ep01.review.jsonl"
```

在 `notes.jsonl` 区分事实、行为、推测、冲突。`review` 可填 `pending`、`accept`、`reject`。`at` 可写时码、段落或页码。改写成记忆前回看原文，明确谁做了什么。

```jsonl
{"id":"lantern","source":"novel","at":"第 7 段","kind":"fact","review":"accept","text":"云舟独自修好码头旧灯，把松掉的铜线绕紧了。"}
{"id":"reply","source":"novel","at":"第 9 段","kind":"behavior","review":"accept","text":"有人夸手巧，他把功劳分给借工具的人。"}
{"id":"rumor","source":"novel","at":"第 11 段","kind":"conflict","review":"pending","text":"另一人口述旧灯是换新的，待核对。"}
```

`memories.jsonl` 只引用确认的 `fact`。存在实质矛盾时先暂缓有争议的部分；本例直接描写证实修灯，冲突的是旁人的传言。`topic` 复用稳定主题，`cues` 放真实用户会说的具体词组。

```jsonl
{"id":"repair","topic":"pier_light","refs":["lantern"],"cues":["码头旧灯","修灯笼","旧灯修好"],"text":"我把码头旧灯里松掉的铜线绕紧，灯又亮了。"}
```

编辑 `$role/card.json`，保留顶层 `spec` 和 `spec_version`，把下列内容写在 `data` 对象里。练习可以用它替换整个 `data` 对象。世界书先保留空列表。

```json
{
  "name": "云舟",
  "description": "我叫云舟，在南岸开渡船。手不忙的时候爱修点旧东西。",
  "personality": "有人夸奖时会想起帮过忙的人。遇到小意外，先想个马上能试的办法。",
  "scenario": "刚系好缆绳，和常来坐船的熟人说话。",
  "first_mes": "船还有一会儿才开。你要坐船头，还是来后面避避风？",
  "mes_example": "<START>\n{{user}}：今天靠岸靠得真稳。\n{{char}}：也得亏岸上那位接绳接得准。"
}
```

`checks.jsonl` 各行独立运行。`seeds` 传私有记忆 ID，`world` 传实际动态命中的世界书 `uid` 字符串，二者都按全集比对，空数组要求零命中。`contains` 和 `excludes` 检查真正组装好的系统消息，不匹配用户问题。这两项须为非空字符串数组，不需要时直接省略字段。每题至少一个断言。

```jsonl
{"id":"repair_detail","ask":"你是怎么把码头旧灯修好的？","seeds":["repair"],"world":[],"contains":["铜线"]}
{"id":"quiet","ask":"今天想看一会儿水面。","seeds":[],"world":[],"contains":["接绳接得准"],"excludes":["铜线"]}
{"id":"unearned","ask":"我什么时候和你一起去修东西了？","seeds":[],"excludes":["我们一起修"]}
```

`assets.jsonl` 和 `clips.jsonl` 可以保持空白。只会复制七个基础文件、登记过的白名单媒体，以及按台账生成的背景 JSON。不要编辑占位 SVG 内容。改用 PNG、WebP 或 JPG 时同时更新包清单、主题清单并逐个登记，详见[形象篇](visuals.md)。参考音与训练的例子在[声音篇](voice.md)。

## 4　分开检查、打包和安装

```powershell
& $py -B -X utf8 -m tools.character_lab check --work $work
if ($LASTEXITCODE) { throw '检查 error 中的题号、命中项和拦截原因' }
& $py -B -X utf8 -m tools.character_lab check --work $work --hybrid
if ($LASTEXITCODE) { throw '确认最小档向量模型和实际召回结果' }
$export = Join-Path $private ('export-' + [guid]::NewGuid().ToString('N'))
& $py -B -X utf8 -m tools.character_lab build --work $work --out $export --hybrid
if ($LASTEXITCODE) { throw '建包失败' }
Get-ChildItem -LiteralPath (Join-Path $export $id) -Recurse -File
```

没有本地向量模型时可独立完成默认全文检查和不带 `--hybrid` 的打包，记录“向量未测”。有模型时两种都跑。不要靠删掉没通过的断言换取绿灯。检查回执中的文件列表和哈希，确认成品里没有原稿、内部注释、绝对路径或题库。`build` 的 `--out` 是父目录，工具会新建 `<id>/`。打包不等于允许分享。

想查一个具体问题时执行下列命令。即使断言未通过，`--explain` 也会保留本轮分词和候选分数。分词可能含私人词语，只在本机检查。`rank` 的键是私有记忆 ID，`fts_pos` 反映全文匹配，`sem_norm` 反映语义匹配，`final_score` 与 `threshold` 对比时还要看 `blocked`。没有候选就先查来源、线索和分词。不同模式的阈值不同。

```powershell
$review = & $py -B -X utf8 -m tools.character_lab check --work $work --explain | ConvertFrom-Json
$review.checks | Where-Object { $_.failed.Count -gt 0 } | ConvertTo-Json -Depth 10
```

例如用户问“这把蓝伞的伞面要换掉吗”，检索词可能只剩“伞面、换掉”。回看原稿中确有修补伞面的细节时，补上对应事实和常用别称，再加“我想换掉灯泡”做反例。不要把问题原句原封不动地加进所有条目。

已确认要安装到 `profile` 所示目录后再执行。`install` 从草稿重新校验并安装，比较其 `files` 与刚才的 `build` 回执。目标已存在就退出，不合并、不替换、不自动激活。

**角色文件夹已经不在，旧 ID 仍可能占用。** 工坊也会检查系统保留名、插件登记、旧设置、覆盖目录、会话和记忆记录。冲突时为独立角色选新 ID，新建草稿并迁入经核对的内容。不要删库或清覆盖目录来腾名字。构建拦下私人配置或疑似凭据时，只保留模板需要的公开字段，密钥由用户在本机设置页填写。检查通过仍要人工审查自由文本。

```powershell
& $py -B -X utf8 -m tools.character_lab install --work $work --hybrid
if ($LASTEXITCODE) { throw '保留原包，核对 ID、覆盖目录和测试结果' }
```

按[实际验收](evaluation.md)在网页切换和复测。要迭代时先在私有草稿修，`check` 后导出到新目录，做文件差异比较。涉及当前 ID 的替换、历史记录和回退，单独按接手步骤执行。
