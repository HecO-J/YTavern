# DESIGN.md — YTavern 视觉设计与前端工程契约

## 1. 前端技术栈与构建边界
- **技术选型**：开发期使用 `Vite + TypeScript + Preact (@preact/signals)` 保证强类型契约、无 `innerHTML` XSS 风险与极简组件体积；
- **交付方式**：编译产出的纯静态 `frontend_dist/` 由后端 `FastAPI` 直接托管，**目标用户电脑零 Node.js 运行时依赖**。
- **角色中立原则**：`frontend/src/**` 与 `frontend/index.html` 严禁硬编码具体角色名或昵称，所有角色文案从 `characters/<id>/pack.json` 读取。

## 2. 四套正式主题与正交色彩体系（@layer 分层）

### 2.1 层叠架构与红线
- `styles/tokens.css` 声明显式级联层：`@layer tokens, theme-surface, accent-color, theme-accent-harmony, components;`，`@media (forced-colors: active)` 保持非分层以确保高对比度系统模式始终生效。
- **禁止**全屏铺设纸纹、渐变罩层或边框装饰，保证消息气泡间隙透出 100% 原始壁纸像素，且不污染 `?stage=character` OBS 透明采集页。
- **4 主题 × 昼夜 × 5 强调色（共 40 组）**在极端纯白/纯黑壁纸与最低 `0.78` 气泡浓度下均须满足 **WCAG >= 4.5:1**；桌面托盘使用的 `--surface-menu` 保持不透明，确保 10 组强调色与昼夜托盘色板清晰可辨。

### 2.2 四套正式主题（全局生效，不随角色切换重置）
1. **清朗（`classic`）**：原版清爽优化，保留 5 色强调色全套基调、顶部 1px 光学高光边与清晰阴影层级。标题用 `Noto Serif SC / Source Han Serif SC / Songti SC / STZhongsong`，正文用 `HarmonyOS Sans SC / PingFang SC / Microsoft YaHei UI / Noto Sans SC`，模型与元数据用 `JetBrains Mono / Cascadia Mono / Consolas`。
2. **青瓷（`porcelain`）**：白昼温润宣纸青瓷 + 深夜墨青暖漆；卡片与顶栏表面内嵌极淡纸纹与釉面顶边高光，动效克制舒展（行高 `1.76`）。标题用 `Noto Serif SC`（`500` 字重 + `0.06em` 宽字距），正文用无衬线黑体，元数据用 `Cascadia Mono / Consolas`。
3. **琉璃（`starlight`）**：白昼白琉璃 + 深夜冰琉璃；顶栏、输入栏、演唱条、设置弹窗与剧场框采用高透毛玻璃（`backdrop-filter: blur(22px) saturate(1.65)`）与双层光学描边，长聊天气泡保持实底 + 琉璃高光边以维持 60fps 滚动。使用现代几何无衬线（`Segoe UI Variable / HarmonyOS Sans SC / PingFang SC / Microsoft YaHei UI`）与等宽数字。
4. **素笺（`ephemera`，默认浅色、鸢羽蓝）**：东方刊物画框与温润书卷纸感；气泡内嵌双发丝边框与收敛圆角（按比例映射到 `6–8px`，不修改用户滑块原值），不加左侧外移时间轴以保证交互位置不变。标题与正文采用标准 `400/600` 字重衬线体（不回退点阵 `SimSun`），`*动作描写*` 使用楷体（`LXGW WenKai / Kaiti SC / STKaiti / KaiTi`，不强行斜体拉斜）。

## 3. 交互位置不变与布局规则
- **交互位置不变**：切换主题只改色彩、材质、字体与动效气质，不改变顶栏按钮顺序、输入栏左右控件、右下角舞台坞、消息操作或设置 4 组 17 分类结构（「上下文工作台」独立列在「记忆」下方，旧版记忆隐藏该项。「系统」末尾为「诊断」「关于」，分类入口不加数量角标）。
- **主界面布局**：默认使用贴顶通栏和常规气泡，正文字号 15px，聊天列宽 840px，气泡圆角滑块 19px，气泡底色浓度 88%；支持在设置中切换悬浮顶栏、`剧场字幕`（Galgame）模式与 6 锚点可拖拽歌曲播放器。
- **3D 舞台红线**：`warudoPointer.ts`、`warudoTouchFeedback.ts`、`warudoTouchSfx.ts` 保持只读；剧场模式外壳 `pointer-events: none`，仅对话框 `pointer-events: auto; z-index: 10`，历史与思考弹层使用原生 `<dialog>`，确保上半屏摸头交互原样生效。
- **语音与思考沉浸体验**：气泡语音重读统一为无情绪词条的纯净胶囊；思考过程默认在消息内隐藏，有记录时可经楼层 `···` 菜单查看，避免流式思考阶段出现空白气泡。

## 4. 动效与验收门禁
- 仅对 `transform`、`opacity` 做动画，统一弹簧与缓动变量并完整尊重 `prefers-reduced-motion: reduce`；昼夜/主题切换通过安全封装的 View Transition 触发轻量跨淡，流式输出、唱歌中或后台页签静默降级。
- **验收视口**：`1440×900`、`1024×768`、`1920×900` 桌面设置侧栏一屏显示全部分类。上述视口以及 `768×1024`、`390×844`、`360×844`、`844×390` 及迷你窗（`380×540`）无溢出、无遮挡、无文字裁剪。
