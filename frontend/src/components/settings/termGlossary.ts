export interface TermGlossaryEntry {
  label: string;
  title?: string;
  description: string;
}

export const TERM_GLOSSARY = {
  // 对话模型
  api_key: {
    label: "API 密钥",
    description: "向模型服务商申请的身份凭证，类似访问密码。填写后才能连通云端模型，仅保存在当前电脑本地。",
  },
  protocol: {
    label: "接口类型",
    description: "按服务商说明选择。Chat Completions 对应「OpenAI 兼容」，Responses API 对应「OpenAI Responses」。直连 Claude 或 Gemini 的原生接口时选「Anthropic」或「Gemini」。",
  },
  openai_responses: {
    label: "OpenAI Responses API",
    description: "服务商支持 Responses 时可选这个接口。酒馆每轮从本机带上需要的历史，关闭服务端对话状态存储。服务商仍可能保留安全监控日志。",
  },
  vendor_dialect: {
    label: "厂商方言",
    description: "同样是开启思考，不同厂商要求的写法可能不同。自定义网关可按网关说明选择对应厂商，不确定时先用「标准兼容」。",
  },
  capability_source: {
    label: "能力来源",
    description: "「远端拉取」是服务商返回的资料，缺项会参考内置的「厂商规则」。你核实后填入的「手动覆盖」值优先使用。",
  },
  connection_test: {
    label: "测试连接",
    description: "「快速测连」只检查能否接通，模型允许时会关闭思考。「按当前配置实测」会带上已保存的思考设置。两种测试都可能收费，实际聊天耗时还会随思考深度变化。",
  },
  base_url: {
    label: "接口地址",
    description: "模型服务的网络入口链接（通常以 /v1 结尾）。官方直连保持默认即可，使用中转站时替换为服务商提供的地址。",
  },

  // 预设
  preset: {
    label: "预设",
    description: "打包好的模型生成参数与提示词排列规则，决定角色回复的语气风格、篇幅长短与稳定程度。",
  },
  temperature: {
    label: "回复随机性",
    description: "控制回复内容的发散程度（Temperature）。数值越低越稳重克制，越高越活泼有创意，过高时容易偏题。",
  },
  top_p: {
    label: "Top P",
    description: "控制模型每次选词的候选概率范围。数值越小用词越保守，通常保持默认即可，无需与「回复随机性」同时大幅调整。",
  },
  tokens: {
    label: "词元",
    description: "大模型计算文本长度与用量的最小单位（Token）。中文环境下约 1 个词元对应 1～2 个汉字。",
  },
  squash_system: {
    label: "合并相邻指令",
    description: "将连续发送给模型的系统说明合并为一条消息。部分对消息格式校验较严格的模型接口需要开启此项。",
  },
  prompt_slots: {
    label: "槽位",
    description: "发送给模型的完整指令被拆分成的各个内容块（如人设、世界设定、记忆、聊天记录等），排列顺序会影响模型关注权重。",
  },

  // 世界设定
  world_info: {
    label: "世界设定",
    description: "存放背景设定、地点、人物关系等补充资料的词典。聊到相关话题时自动提供给角色参考，避免每轮都占用大量额度。",
  },
  world_info_trigger: {
    label: "始终带入 / 关键词触发",
    description: "「始终带入」指每轮对话都固定发给角色；「关键词触发」指仅当对话出现指定词语时才临时带入，更节省上下文额度。",
  },
  world_info_order: {
    label: "权重",
    description: "多条设定同时生效时的排列优先级，用于决定各条设定在提示词中的先后顺序。",
  },

  // 记忆
  global_impressions: {
    label: "共享记忆",
    description: "开启后，角色对你的核心印象会跨越不同对话持续保留；关闭后，每次新建对话都会从零开始认识。",
  },
  memory_archive: {
    label: "整理旧对话",
    description: "当对话轮数变长时，将较早的聊天内容提炼为简短摘要保存，既减少模型用量，也让角色能够记住更久以前的往事。",
  },
  watermark: {
    label: "高低水位分段封窗",
    description: "原话长度或轮数达到上限的 85% 时，后台开始分批整理较早的问答，目标是让两项都回到 65% 以内。这样能少改动每轮开头的内容，方便服务商复用缓存。原记录会保留。",
  },
  summary_budget: {
    label: "后台记忆整理预算",
    description: "单独限制后台每次整理时发给摘要模型的内容，默认 32K。聊天切到 1M 时，这项预算不会跟着增加。分批整理可能产生多次费用。",
  },
  recall_mode: {
    label: "回忆方式",
    description: "角色检索历史记忆的策略。「按意思查找」支持语义联想，换一种说法也能记起；「综合查找」同时结合关键词与语义。",
  },
  rag_min_score: {
    label: "最低相似度",
    description: "语义查找的严格程度。数值越高，仅高度相关的旧记忆才会被带入；调低更容易联想往事，但也可能带入无关片段。",
  },
  rag_token_budget: {
    label: "回忆长度上限",
    description: "以模型词元计，限制每次回复最多带入多少历史记忆，避免挤占当前对话空间。",
  },

  // 语音朗读
  voice_lora: {
    label: "角色音色",
    title: "角色音色（LoRA）",
    description: "针对当前角色单独微调训练的音色权重。开启后朗读声线会更贴近角色本人。",
  },
  voice_breath: {
    label: "句前换气",
    description: "在部分句子开头加入轻微吸气声，使语音朗读的停顿与呼吸感更接近真人说话。",
  },
  voice_stream_first: {
    label: "流式语音提速（实验性）",
    description: "第一句话边算边播。注意：在 8 GB 显存笔记本上流式分块可能重复计算导致反而变慢，一般建议关闭，改用「首句短句抢跑」。",
  },
  voice_fast_first_clause: {
    label: "首句短句抢跑",
    description: "每轮回复的第一句话在 16 字左右的逗号处先整句抢先开口，缩短等待时间且完全不损失音质。",
  },
  voice_compact_pauses: {
    label: "紧凑聊天节奏",
    description: "温和缩短句子里过长的空白停顿并按情绪微调句间气口，不改动人声波形，让说话更干脆自然。",
  },
  voice_paralinguistic: {
    label: "句内轻笑与叹气",
    description: "允许角色在合适台词中自然带出轻笑、轻叹、轻换气与重点词重读；聊天气泡文字保持清爽不显示标签。",
  },
  voice_instruct_emotions: {
    label: "原生指令情绪",
    description: "遇到耳语悄悄话、委屈低落、认真小生气等稀缺情绪时，自动用情绪指令配合角色音色演绎，补齐日常参考音覆盖不到的情绪。",
  },
  voice_hw_accel: {
    label: "语音硬件加速",
    description: "调用独立显卡加速语音合成，显著缩短等待时间；如旧型号显卡遇到兼容异常可关闭。",
  },
  voice_yield_gpu: {
    label: "合成时舞台让出 GPU",
    description: "合成语音期间临时降低 3D 舞台帧率，将显卡算力优先分配给语音合成；开口说话后立即恢复流畅。",
  },

  // 音乐库
  vocal_separation: {
    label: "人声分离",
    description: "通过本地离线模型将一首完整歌曲拆分为「纯人声」与「纯伴奏」两条音轨，用于清唱或纯音乐背景播放。",
  },
  vocal_dereverb: {
    label: "去混响",
    description: "消除分离后纯人声中残留的空间混响与回音，使角色清唱听起来更清晰贴耳。",
  },
  lyrics_align: {
    label: "字字对轴",
    description: "分析歌曲中每个字发声的精确起止时间点，用于提升歌词滚动同步精度与 3D 角色嘴型贴合度。",
  },

  // 形象 / 交互 / 远程
  vrm_format: {
    label: "VRM",
    title: "VRM 模型格式",
    description: "通用的 3D 虚拟形象标准文件格式（.vrm），可直接拖入或上传作为当前角色的新服装。",
  },
  physics_stiffness: {
    label: "摆动硬度",
    description: "控制头发、裙摆等物理飘动部件的弹性程度。数值越大越挺括稳重，数值越小越柔软轻盈。",
  },
  vision_helper: {
    label: "视觉辅助模型",
    description: "当当前主对话模型本身不支持看图时，由该视觉模型先识别你的屏幕或摄像头画面，再将内容转述给主对话模型。",
  },
  easytier_peers: {
    label: "EasyTier 中继节点",
    description: "允许外网连接后，EasyTier 会尝试联系配置的节点建立虚拟网络。局域网直连地址仍使用 HTTP。",
  },
  remote_permission: {
    label: "设备权限",
    title: "畅聊安全 / 允许完整管理",
    description: "畅聊安全可读会话与记忆、切换角色、聊天、调整部分偏好和听歌。管理历史、导出、日志和插件需要完整管理。设备授权、数据库快照与视觉采集仅限本机。",
  },

  // 外观、通话、会话与诊断补充词条
  galgame_mode: {
    label: "剧场字幕",
    description: "将角色居中放大显示，只在画面底部呈现当前对话字幕与输入框，适合专心看角色和听语音；点「历史」可随时翻看完整记录。",
  },
  scrim_opacity: {
    label: "气泡底色浓度",
    description: "控制聊天气泡底色的不透明度。调高时文字在复杂壁纸上更清晰，调低时背景画面更通透。",
  },
  live_voice_call: {
    label: "自由通话",
    description: "开启后无需按住按钮，对着麦克风说话停顿片刻即可自动发送并听角色开口回应，像打电话一样连续聊天。",
  },
  barge_in_mode: {
    label: "语音打断方式",
    description: "自由通话时，决定你在角色说话期间能否直接开口打断。「外放保护」会过滤扬声器回声防误触；戴耳机时选「耳机模式」响应更灵敏。",
  },
  branch_checkpoint: {
    label: "对话分支",
    description: "从某条消息分出一条新的聊天走向，互不影响；「检查点」则是给当前节点留一份只读存档，方便以后从这里重来。",
  },
  test_session: {
    label: "临时对话",
    description: "单独保存聊天记录，不积累主陪伴记忆。只有勾选并确认后才会移入回收站。",
  },
  diagnostics_bundle: {
    label: "排查包",
    description: "导出当前资料目录的服务日志和环境摘要。默认只含本次运行。系统会尝试遮盖敏感字段，分享前请自行检查。",
  },
} as const satisfies Record<string, TermGlossaryEntry>;

export type TermGlossaryId = keyof typeof TERM_GLOSSARY;
