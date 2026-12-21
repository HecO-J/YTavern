# YTavern 内置技能

在 Agent 中打开能看到 `start.bat` 的项目根目录。支持技能选择的客户端可输入表中的 `$名称`。其他客户端可直接说“请读 `.agents/skills/README.md`，按我的任务打开对应的 SKILL.md 并执行”。不需要复制文件到个人技能目录。

| 我想做的事 | 打开 | 可以直接发给 Agent 的话 |
| --- | --- | --- |
| 第一次安装、升级或启动报错 | [安装与启动](setup-tavern/SKILL.md) | 用 `$setup-tavern` 检查电脑和离线包，装好适合我的档位，带我在网页连接模型。 |
| 只有剧情、台词或录音，想还原一个角色 | [从素材还原角色](recreate-character/SKILL.md) | 用 `$recreate-character` 先确定角色版本与关系，整理素材，做独立文字版。检验错认经历、前后矛盾和多轮追问，声画按需加入。 |
| 已有定稿或角色卡，想装进酒馆 | [制作角色包](create-character-pack/SKILL.md) | 用 `$create-character-pack` 把现有设定、世界书和立绘装成新角色，切出再切回，检查旧对话。 |
| 有授权录音，想听参考音或训练 | [训练和盲听音色](cosyvoice3-lora-training/SKILL.md) | 用 `$cosyvoice3-lora-training` 核对语料，先听零样本，比较训练前后的同一组新句子。 |
| 有 VRM 或 PMX，想在舞台换装 | [导入 3D 衣装](import-3d-outfit/SKILL.md) | 用 `$import-3d-outfit` 把衣装加入指定角色，保留原衣装，检查预览、动作与切换。 |

只做插画或 Live2D 时看[形象指南](recreate-character/references/visuals.md)。觉得角色说话不像、记错人或串档时，先做[定位与对照](recreate-character/references/evaluation.md)。已有设定可以直接装配，声音和动态形象均可独立选用。

## 先试一次，无需密钥

安装轻量环境后，在项目根目录打开 PowerShell。两套练习都用原创虚构角色，不调用聊天服务，不改变当前角色或常用对话。

**闻汐 · 快速检查**　创建一个留在临时目录、可供翻看的样例。六题检查背景记忆、换问法、世界书和不应触发的情境。

```powershell
$py = '.\.venv\Scripts\python.exe'
$work = Join-Path ([IO.Path]::GetTempPath()) ('yt-demo-' + [guid]::NewGuid().ToString('N'))
& $py -B -X utf8 -m tools.character_lab demo --work $work
if ($LASTEXITCODE) { throw '示例未通过，请查看 error' }
$work
```

**栖林 · 学会排错**　从七段字幕开始，故意引入三种错误，再恢复原件，做 26 题检查、试装与重复安装保护。脚本结束时自动清理本次演练资料。[查看练习原件和判定方法](recreate-character/references/workshop.md#栖林练习)。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 .\.agents\skills\recreate-character\scripts\lesson.py
```

已安装本地向量模型时，可在任一命令末尾追加 `--hybrid`。练习能证明进入模型的资料是否正确，实际回复仍需结合目标模型验证。

## 把自己的材料放在哪里

把原件、待核实笔记、角色草稿和留出题放在项目外的私有工作区。先检查角色 ID 和 `profile` 返回的资料路径，再决定是否安装。内置练习与技能共用这版项目的命令行工具，升级时保留完整的 `.agents` 目录。找不到它时请确认已解压完整项目并打开了正确的根目录。

[回到使用说明](../../README.md) · [Agent 工作约定](../../AGENTS.md)
