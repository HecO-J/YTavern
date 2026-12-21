# 形象制作与实装

用户不需要形象时直接跳过。没有可用美术时保留模板占位图，文字和声音可继续验收。已有成品时先识别格式与授权范围，在副本上工作。模型发现、渲染、动作自然、用户认可分别记录。

| 现有素材 | 推荐入口 | 最小验收 |
| --- | --- | --- |
| 头像、透明立绘 | 静态 2D | 头像、半身、全身在浅深底色均清楚 |
| 经许可的分层 PSD、可编辑工程 | 拆层、补画、网格绑定、导出 P2LRT | 同一张脸能眨眼、说话、转向，遮挡无破洞 |
| `.p2lrt` | 直接按下文放入自建角色 | 本机 WebGL 能加载、切换和恢复 |
| `.moc3`、`.model3.json` | 确认是否另有可编辑源文件、可用运行时或获准改制的静态图 | 向用户说明格式差异，保留原件 |
| `.vrm` | Unity 舞台 | 模型、表情、视线、口型和动作可用 |
| `.pmx` 与纹理 | 离线转换为 Unity 资源包 | 贴图、骨架、表情、材质和版权信息完整 |

## 1　把人物身份和画面风格分开验收

向用户现有资料找**身份参照**和**画面质量参照**，二者可以是不同图。前者定眼距、眼尾、下颌、发际、标志发束、配饰朝向、服装轮廓与比例，后者定线条、材质、色彩层次和完成度。记录“不可改、可试、不要出现”各几项。先出等比例脸部近景、半身、全身，在聊天实际显示尺寸下并排检查。用户指出眼睛、脸型或精细度不对，先改基础图，再投入绑骨和动作制作。

建议按 `art/v01/`、`art/v02/` 分开保存设定稿、未合并工程、导出版本和同一机位截图。脸部与姿势验收要有固定基准。确认过的版本留在原位，新候选使用不同 ID。模型文件体积、图层总数和“已经能动”都不能代替视觉验收。

## 2　单张立绘

从获准使用的原图导出透明 PNG 或 WebP，保留边缘和必要留白。分别在纯白、近黑、棋盘格和真实背景看碎发、白边、锯齿、衣角、指尖是否被裁。头像另裁正方形，缩小到实际列表尺寸看辨识度。用于包内资源时按[工作区说明](workshop.md)把图放到 `$role/themes/shared/`。

1. 在 `sources.jsonl` 登记 `split=build`、`uses=["visual"]` 的来源。下例使用 `art01`。
2. 将 `pack.json` 的 `cover_image` 和 `cutout_image` 分别设为 `themes/shared/avatar.png`、`themes/shared/body.png`。
3. 将 `themes/themes_manifest.json` 的 `shared.avatar_url`、`shared.cutout_url`、`shared.portrait_default` 和浅色、深色每个 `packs[].portrait_url` 改成相应 `/assets/pack/themes/shared/文件名`。头像使用 avatar，立绘使用 body。独立壁纸和缩略图也要登记及核对。色系变化时注意文字对比度。
4. 每个新增文件在 `assets.jsonl` 登记一次。模板 SVG 作为占位原件保留，不把任意来源的脚本型 SVG 引入包。

```jsonl
{"id":"avatar","source":"art01","path":"themes/shared/avatar.png"}
{"id":"portrait","source":"art01","path":"themes/shared/body.png"}
```

网页「设置 → 形象」上传适合个人覆盖。要交付给另一位用户的成品，务必在全新资料目录核对，防止作者自己的上传图掩盖了包里缺件。

## 3　Live2D 路线

本版网页适配器 `live2d_web` 加载的是 [PSD2Live](https://github.com/tsunehimatoi/psd2live) 的 `.p2lrt` 运行文件。`.psd2live` 为编辑工程。[Cubism 导出文件](https://docs.live2d.com/en/cubism-editor-manual/export-model3-json/)属于另一套格式。不要把 `.moc3`、压缩包、PSD 或单张 PNG 改后缀冒充模型。只有 Cubism 成品时保留原始依赖，核对是否有授权的可编辑源稿；没有就先用允许的静态图。

### 从立绘到可动模型

1. **逐层补全遮挡。** 保持统一画布、原点和图层定位。分离后发、颈肩、脸底、眉、眼白、虹膜、瞳孔、高光、上下眼睑、嘴唇、口腔、齿舌、刘海、侧发、配饰、衣领、袖、手和道具。关掉刘海看额头，抬臂看腋下，摘配饰看衣料。补画不可见区域，避免转动后露透明洞。
2. **从脸开始绑定。** 在眼角、唇角和轮廓转折处增加网格密度，平整区域适当减点。闭眼时虹膜不漏出、眼角不乱跑。张口改变上下唇和下颌关系，检查牙、舌和口腔遮罩。左右转头时远侧轮廓应缩短，近侧有体积变化。平移整张图无法通过这项验收。
3. **分层运动。** 先校准中立姿势、左右、上下和对角极限，再让身体带动头、发根带动中段和发梢。测试急停、连续反向、高低帧率。减少整片头发同速摆动、硬折和穿肩。衣物和手持物分别做遮罩、前后层次及互斥姿态。
4. **对齐参数。** 确认模型实际暴露的参数名、范围和中立值。网页用 `ParamMouthOpenY` 和 `ParamMouthForm` 驱动口型，舌头、噘嘴、躯干和表情视模型而定。眨眼和情绪眼型需要叠加测试。停顿和打断要闭嘴，持续笑时也应能说话。先确认基础口型，再试频谱动作。详情看[适配器](../../../../frontend/src/avatar/Live2DStageAdapter.ts)。
5. **导出和装机。** 编辑工程与分层原图留在私有工作区，运行包只放模型、缩略图和清单。先在制作工具中重开导出件，再进入真实网页。不把序列帧、编辑器预览或网格检查通过当作酒馆实装。

### 目录与清单

以 `$role/live2d/harbor_v1/` 为例，放入 `model.p2lrt`、`thumb.webp` 和以下 `live2d.json`。模型 ID 取目录名。无缩略图时删掉 `thumb` 字段和对应资产行。视框为归一化的左、上、宽、高，数值按原画重新确定。

```json
{
  "name":"港口常服",
  "version":"1.0",
  "rig_file":"model.p2lrt",
  "thumb":"thumb.webp",
  "default_tuning":{"zoom_scale":1.0,"offset_x_pct":0,"offset_y_pct":0,"opacity":1},
  "views":[{"name":"全身","box":[0,0,1,1]},{"name":"近景","box":[0.18,0.02,0.64,0.64]}],
  "default_view":"全身"
}
```

在 `pack.json` 填 `default_live2d_model_id` 为 `harbor_v1`。可加已有的 `default_live2d_view`。`pose_groups` 的分组和条目顺序与运行文件的真实序号一致。新增 `emotion_map` 先从实际可见的表情 ID 查起，避免复制别的模型的映射。

```jsonl
{"id":"rig","source":"art01","path":"live2d/harbor_v1/model.p2lrt"}
{"id":"rig_meta","source":"art01","path":"live2d/harbor_v1/live2d.json"}
{"id":"rig_thumb","source":"art01","path":"live2d/harbor_v1/thumb.webp"}
```

查看 `/api/avatars` 的 `pack_id` 和 `manifests`。选择目标模型，检查浏览器拉取的 `model_url`、缩略图、WASM 和 WebGL。列表可见但画面空白时，分别查模型版本、资源响应是否误返回 HTML、WebGL 上下文、透明度和视框。`user_data/live2d/` 里的同名模型会参与发现，角色目录下的同名资源优先，换独立 ID 并在新资料复查。

## 4　Unity 3D

先读模型条款，核对使用者、用途、修改、转格式和再分发权限。VRM 还有[模型自身的元数据](https://vrm.dev/en/vrm/vrm_features/)。保留作者、许可和原始链接。不要默认把衣装文件许可扩展到全部模型。按[导入步骤](../../import-3d-outfit/SKILL.md)操作，Unity 工程的准确版本以 `ProjectVersion.txt` 为准。PMX 的纹理、大小写、相对目录与原件保持一致。

工作区里使用 `$role/stage/outfits/sailor/`。清单 `outfit.json` 可从 `{"id":"sailor","name":"水手服","series":"custom","format":"vrm","asset_file":"model.vrm"}` 起步。把清单、`model.vrm`、实际存在的 `thumb.png` 逐一登记在 `assets.jsonl`。PMX 使用转换器输出的 `model.yousapack` 和配套清单，保留映射。`pack.json.default_stage_outfit_id` 用同一个衣装 ID。

```powershell
$running = Get-Process -Name YousaStage -ErrorAction SilentlyContinue
if ($running) { throw '已有舞台在运行，先核对归属，避免干扰当前会话' }
$wardrobe = Join-Path $role 'stage\outfits'
$shot = Join-Path $work ('preview-' + [guid]::NewGuid().ToString('N') + '.png')
& $py -B tools/stage/lookdev_hot_tune.py oneshot --outfits-root $wardrobe --outfit sailor --out $shot
```

核对回执的衣装 ID、非零前景像素、截图内容与透底。先固定灯光、机位和姿势，记录原始效果。手臂异常时先检查左右骨骼、绑定姿态、权重和局部坐标。对照坐姿全身、肩肘近景和手腕，避免靠旋转整个人掩盖局部问题。脸色偏差先比同光源不同衣装，再逐项排查面部材质、sRGB、亮度和色调。只改自己的衣装副本，每次只调一项。

## 5　验收矩阵

同一视口对比冷启动、切角色、切衣装、刷新和重启。保存实际窗口截图与失败条件，至少覆盖下列组合。

- 深色、浅色、复杂背景，桌面宽屏与窄屏。角色不挡输入框、字幕或设置按钮，近景不截眼，远景不切脚。
- 中立、闭眼、微笑、大笑、皱眉、说话、停顿、被打断。眼睑不漏白，嘴形能回零，情绪能解除。
- 左右转头、低头、抬手、触摸反馈、视线跟随和换装。检查遮挡、穿模、材质偏色、手臂反折、头发延迟和重复动作。
- 每次关闭舞台确认相关进程和显存可释放。收起设置后继续聊几轮，检查输入延迟、音画同步和切回静态图的能力。

只有静态检查时明确写“文件结构已通过，未见实机画面”。用户只要 2D 时，无需安装 Unity 或运行 3D 测试。
