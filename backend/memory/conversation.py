"""Short-lived conversational choices. No inferred relationship scores or personal calendar."""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import re

from backend.prompt.card_loader import ytavern_options


_ACK = re.compile(r"(?:嗯+|哦+|好[的吧]?|行|谢了|谢谢|知道了|\.{2,}|…+)[。！？~！.， ]*")
_AGREED = re.compile(r"(?:(?:好[的吧]?|行|可以|嗯+|成)[，,！!。 ]*)?(?:那就?|就)?"
                     r"(?:这么定|这样定|说定|说好|一言为定|成交)(?:了|啦|咯|吧)?[。！!~. ]*")
_QUOTE = re.compile(r'“[^”]*”|‘[^’]*’|「[^」]*」|"[^"]*"|《[^》]*》')
_REPORT = re.compile(r"(?:台词|引文|翻译|演示|举例|如果|假如|他说|她说|.{0,12}(?:跟我说|告诉我|说[:：]))")
_BEGIN = r"(?:(?:那|就|先|请|想|我想|我|自己|一个人|让我|给我|咱们|我们|你|能不能|陪我|我想自己|陪着我|在这|在这儿|麻烦|现在|今天|今晚|这会儿|暂时|这段时间)){0,6}"
_UNIT = r"(?:半(?:个)?小时|[一二两三四五六七八九十\d]{1,3}(?:个)?(?:分钟|小时))"
_PAUSE = re.compile(
    _BEGIN + r"(?:(?:静一静|安静|静静|静一下|静会儿|静一会儿|清静|独处|一个人待|自己待|坐一会儿|坐会儿)"
    rf"(?:{_UNIT}|一小会儿?|一会儿?|一下|会儿?|点|一阵子?)?|"
    r"(?:先别|别|不用|不要|别再|不要再)(?:来|一直|给我)?(?:打扰我?|找我|回复我?|说话|出声|发消息|聊天|吵我|发信息))"
    r"(?:就好|就行|就可以)?(?:一会儿?|了|吧|啊|啦|哦|呀|嘛|好吗|好不好|好不|可以吗){0,3}[？?]?")
_NO_TOPIC = re.compile(
    r"(?:那|请|你|就|先|现在|这会儿){0,3}(?:不用|不必|不要|不许|别|没必要|不需要)"
    r"(?:你|再|老是|一直|硬|硬要|刻意|特意|特地|专门|勉强|为了?我|给我|陪我|跟我){0,3}"
    r"找(?:个|什么|新的?)?(?:话题|话说?)(?:了|啦|啊|吧|呀)?[。！!~ ]*")
_QUIET_SELF = re.compile(
    r"(?:我|今天|今晚|现在|这会儿?|暂时|有点儿?){0,4}不太?想(?:再|多)?(?:说话|聊天)(?:了|啦)?[。！!~ ]*")
_QUIET_VISIT = re.compile(
    r"我(?:只是|就是|只|就)?(?:想|过来|来)?(?:这儿|这里|一边)?(?:坐|待)(?:着|一?会儿?)(?:就好|就行|吧)?")
_LISTEN = re.compile(r"(?:先别|别急着|不要|别再|不用|不想|不需要|别)(?:再|先|接着|给我|你|听|聊|说|急着){0,3}"
                     r"(?:问|分析|复盘|出主意|讲道理|建议|讲办法|想办法|安慰|经过|劝|教我|聊这个|聊下去)|只想(?:说说|吐槽)|听我说完")
_NO_EXPLANATION = re.compile(r"(?:我|今天|现在|暂时|这会儿|真的|也){0,5}不想(?:再|多|跟人)?解释(?:了|什么|原因|为什么)?[吧啊啦]?[。！？!]*")
_CONTINUE = re.compile(r"(?:那|请|你|再|给我|跟我|还是){0,4}(?:(?:接着|继续|往下)(?:说|讲|聊)|"
                       r"(?:再|多)?(?:给我|跟我)(?:说说|讲讲))(?:下去|吧|呀|嘛|啊)?[？！?！~]?")
_FLOOR = re.compile(
    r"(?:今天|今晚|接下来|那|好呀|好|现在|这会儿)?[，, ]*"
    r"(?:(?:还是|轮到|换)?你(?:先|来|接着)?(?:讲|说|聊)(?:吧|呗|啦|呀|啊)?"
    r"(?:[。！!，,；; ]+我(?:就|只)?(?:负责|管)?(?:听着?|点头|嗯+|当听众)(?:呢|就好|就行)?)?"
    r"|我(?:就|只)?(?:想|负责|来)当(?:个|一个)?听众)[。！!~ ]*")
_RETURN_FLOOR = re.compile(
    r"我(?:这[边头])?(?:的?事[情儿]?)?(?:已经|都|也)?(?:说完|讲完|忙完|解决|搞定|弄完|处理完)"
    r"(?:了|啦)[。！!，,；; ]+(?:那)?你(?:那[边头]|自己)?呢[？?。！!~ ]*")
_FOLLOWING = re.compile(r"(?:嗯+|哦+|然后呢|后来呢|我在听)[。！!？?~… ]*")
_SPEAKING_HARD = re.compile(r"嗓子(?:都|也|又)?哑|说不出话|说话(?:费劲|累|不方便)|不方便(?:说话|开口)|没法(?:说话|出声)")
_TYPING_HARD = re.compile(r"(?:懒得|不想|没法|不方便)打字|打不动字|打字.{0,4}(?:嫌累|好累|也累|费劲|不方便|费力)")
_ADVICE = re.compile(r"(?:能不能|可以|帮我|给我|你|想请你)(?:再|想|说|来|给|出|提|一个|个|具体|点){0,5}"
                     r".{0,10}(?:办法|(?<![改变])(?<!改了)主意|建议|意见|怎么做)|你觉得我该怎么办")
_NOW = re.compile(r"(?:哎|欸|诶|那|话说|对了|所以|喂|嗯|话说回来)?[，, ]?(?:你呢[，, ]?)?"
                  r"(?:你|你那边|那你|你自己|你这会儿|你这边)?(?:现在|刚才|刚刚|这会儿|这会|今天|最近|今天晚上)?"
                  r"(?:在忙什么|忙啥|在忙啥|在做什么|在做啥|在干什么|在干[嘛吗啥]|干[嘛啥]|忙什么|忙不忙|在忙吗|有空吗)"
                  r"(?:呢|呀|啊|嘞|啦|来着|嘛){0,2}[？?。~！! ]*")
_NEXT_ACTIVITY = re.compile(
    r"(?:诶|欸|哎|对了|话说|嗯)?[，, ]*那?你(?:自己|那边)?(?:接下来|待会儿?|等会儿?|一会儿?|过会儿?)"
    r"(?:呢[，, ]*)?(?:还?要|想|打算|准备)?去?(?:干嘛|[干做忙](?:什么|啥))"
    r"(?:呢|呀|啊|嘞|啦|嘛){0,2}[？?。~！! ]*")
_NUMERALS = "零一二三四五六七八九"
_JOINT = re.compile(
    r"咱俩|咱们(?![家班校村市])|我们(?:俩|一起|一块|两[个人]|那|当时|以前|上次|第一次|曾经|在|玩|做|说|约|编|聊)"
    r"|我们给(?=[^，。！？]{1,16}[起取定]的(?:那个)?名字)"
    r"|你(?:上次|上回|那天|那晚|当时)?(?:来我|帮我|陪我|跟我|和我|替我|给我|带我|送我|借我)"
    r"|我(?:上次|上回|那天|那晚|当时)?(?:帮你|陪你|跟你|和你|替你|给你|带你|送你|借你)"
    r"|我[^，。！？]{1,14}(?:跟你|替你|陪你|帮你)|(?:我.{0,16}你|你.{0,16}我).{0,10}(?:合|一起|一块|同台)"
    r"|(?:第一[回次]|上次|那次)见面")
_PAST_TIME = r"(?:上[回次周]|那[年天晚回场时次]|当[初时年]|第一次|以前|曾经|那会儿|[昨前]天|昨晚|去年)"
_REMEMBER = r"(?:你)?(?:还)?(?:记得|记不记得|想得起|有印象|没忘)(?:吗|吧|么|不|没)?"
_RECALL_LEAD = re.compile(rf"(?:{_PAST_TIME}|{_REMEMBER})[，,]")
# A follow-up question can identify the subject of the first clause. Exclude
# imperatives such as “记得明天提醒我”, which concern a future action.
_RECALL_FOLLOW = re.compile(
    rf"{_REMEMBER}(?:(?:[你我他她]|当时|那[个天回次年时]|谁|怎么|什么|哪)"
    r"[^，,。！？!?]{0,35}(?:吗|么|呢|[？?]))?[？?。！!，,]?")
_RECOGNITION = re.compile(r"就是我[，, ]*你?(?:还|能|没|有没有)?认[出得]")
_CO_CREATE = re.compile(r"(?:一起|一块|共同|合作)(?:来)?(?:[编写画]|创作)|合[编写创]")
_FICTION = re.compile(r"故事|童话|剧本|小说|段子|虚构|虚拟")
_RECALL = re.compile(
    rf"记得|记不记|想得起|还记|忘[没了记]|没忘|印象|{_PAST_TIME}|过(?![去来])|"
    r"认出|时[的穿坐聊说喝]|约好|说好|的第一|了[，,。吧吗？?]|[起取]的(?:那个)?名字|定的|做的|写的|画的|编的|聊的|一起.{1,10}的[，,。吧吗？?]")
_SHORT_RECALL = re.compile(r"名字|叫什么|叫啥|什么(?:工作|职业|颜色|身份|职位|角色)|(?:说|做|答|接|干)(?:了|的|的是|了个)?什么|暗号|口令|密语")
_SPECULATION = re.compile(r"如果|假如|要是|假设|假装|设想|想象|比如|下次|明[天年]|要不要|一起.{0,12}好不好")
_HANDOFF = r"(?:(?:在|去|当|那|上|前|去年|今年|生日|亲手|之前|最早|当面)[^，。！？你我]{0,14})?(?:送|借|递|还|交|塞|寄)给?"
_KEEPSAKE = re.compile(rf"我{_HANDOFF}你的|你{_HANDOFF}我的")
_WORK = re.compile(
    r"歌|乐曲|曲子|旋律|唱|录音|配音|演奏|视频|短片|独白|台词|作品|海报|照片|画的|舞蹈|演的|编曲|弹的|朗[诵读]|小样|剪辑|琴声|demo"
    r"|录的|弹完|画完|草稿|人声|构图", re.I)
_APPRAISAL = re.compile(
    r"夸|评价|怎么样|怎么[看样]|好不好|[得好]听|得.{0,4}好|太棒|厉害|觉得|能[火红赢]|得奖|打[个几]分|跑调|走音|准不准|有进步"
    r"|拿第一|稳不稳|行不行|吹我两句")
_THEIR_PERFORMANCE = re.compile(r"(?:我(?:挺|很|好)?(?:觉得|喜欢|想请|想听|爱听)|我看|听过|夸)你.{0,6}(?:唱|写|画|演|的歌|的曲|的作品)")
_FINISHED_WORK = re.compile(
    r"(?:我[^。！？，,!?你]{0,14}|^(?:刚刚?|总算|终于|才)[^。！？，,!?你他她]{0,10})"
    r"(?:试唱|[录拍剪画弹唱](?:好|完)|写完(?:歌|词|曲|稿))")
_MADE_MEDIA = re.compile(
    r"我(?:给你)?[^。！？，,!?你]{0,12}(?:[唱弹画录奏演](?:的|得|了|完|好)|拉.{0,6}琴|跳.{0,6}舞|"
    r"拍的|拍.{0,5}(?:照|片|视频|这张|那张)|剪.{0,6}(?:片|视频|镜头|开头|结尾)|"
    r"(?:[这那][幅段张个版次首句部]?|的|做的|写的)(?:海报|画|照片|片子|短片|短视频|视频|旋律|歌|副歌|配音|独白|念白|舞|高音|曲子|小样|琴声))")
_ASK_EFFECT = re.compile(r"是不是|有没有|什么颜色|写的什么|[吧吗呢][？?。.！! ]*$|[？?]$")
_ASK_FOR_PRAISE = re.compile(
    r"(?:夸奖|夸(?:夸)?我|鼓励(?:鼓励)?我|表扬我|求个?评价|给个评价|评价一下|打个分)"
    r"(?:一下|两?句|一句)?[吗嘛吧啦呢呀呗啊？?。.！!～~ ]*$")
_OPINION_FOLLOWUP = re.compile(
    r"(?:那|到底|你|其实|说真的|别笑了?|别哄我|说实话|认真[点讲说的]?|说说|[，, ]){0,7}"
    r"(?:就说)?(?:怎么[想看]|觉得呢|说实话|实话|真心话|真的|给几分|觉得怎么样|意见呢|你呢|"
    r"(?:听|看)起来怎么样|抓不抓耳|(?:我?这[个段张幅]?)?(?:节奏|颜色|音色|声音|构图)"
    r"(?:会不会|是不是|好不好)[^，。！？?]{0,6})[呢嘛啊呀吧？?。.！! ]*")
_AUTHORSHIP = re.compile(r"哪(?:一|几)?(?:[句话段]|个(?!人))|谁(?:起|写|画|接|编|提|说)|(?:谁|都是[你我])(?:先|自己)?[接起写说提编画].{0,6}[的呢吗]"
                         r"|(?:谁|哪一?个人|[你我]自己)(?:先|最先|当时)?(?:想(?:出来|到)?的|给.{0,10}[取起]的|取的|开的头)")
_SENSATION = re.compile(r"闻(?:着|到|见|起来)|(?:吃|喝|尝)(?:着|起来|出)|(?:特别|好|很|挺|太|真|超|蛮)好?闻|(?:香|臭|酸|苦|咸|辣)死我")
_PERSONAL_UPDATE = re.compile(
    r"(?:那你呢[，, ]?)?(?:我[还就]?想听|想听|那|还是|请|你|先|再|给我|跟我|接着|继续){0,5}"
    r"(?:(?:我[还就]?)?想(?=听[点听]))?"
    r"(?:(?:说说|说点|说一点|聊聊|聊点|讲讲|讲点|讲一点|听点|听听)"
    r"(?:你那边的(?:小?事[情儿]?)?|你(?:自己)?的近况|你最近的事[情儿]?|(?:你)?自己的(?:小?事[情儿]?)?)"
    r"|[说讲聊]一?[个件]你(?:今天|最近|这几天)(?:在意|碰到|遇到)?的小事儿?"
    r"|听听你最近在忙什么"
    r"|你(?:那边)?(?:今天|最近)?有(?:啥|什么)(?:新鲜事|趣事|好玩的事)[儿情]?吗?)"
    r"(?:吧|呀|啊|嘛|呗|呢)?[？?~]*")
_CALENDAR = re.compile(r"周[几末一二三四五六日天]|[下上这每本]周|星期|礼拜|几号|哪天|[昨前明后]天|[上下]班|"
                       r"周几|工作日|休息日|改期|假期|请假|日程|日期|今天.{0,6}日子")
_CLOCK = re.compile(r"(?:现在|这会儿|都|已经)(?:是|到)?几点|^几点了|现在.{0,4}时间|"
                    r"(?:多久|几天|几小时)没(?:来|找你|跟你|和你|说话|聊)|上次聊天.{0,8}(?:多久|几天|几小时)")
_CORRECTION = re.compile(
    r"(?:啊|哎|哦|等一下|等下|等等|等会儿?|我|刚刚|刚才|是我|那个|不对|抱歉|不好意思|[，, ]){0,6}"
    r"(?:(?:说|讲|弄|记|搞)(?:反|错|混)了|纠正一下|更正一下)(?:[啊呀哈]?[，,。！!：: \n]|$)")


def _content(row):
    text = row.get("display_text") or row.get("raw_content") or row.get("content") or row.get("text") or ""
    if isinstance(text, list):
        text = "".join(b.get("text", "") for b in text if isinstance(b, dict) and b.get("type") == "text")
    return str(text).strip()[:400]


def joint_recollection(text):
    """A question can imply shared history without establishing it."""
    line = _QUOTE.sub("", text[:400])
    for sentence in re.split(r"(?<=[。！？!?；;\n])", line):
        if _SPECULATION.search(sentence):
            continue
        if _RECOGNITION.search(sentence):
            return True
        # A completed action in one clause does not date the next invitation.
        # Keep only explicit time/recall frames across a comma.
        clauses = [part.strip() for part in re.split(r"(?<=[，,])", sentence)]
        for index, clause in enumerate(clauses):
            if _KEEPSAKE.search(clause):
                return True
            if not _JOINT.search(clause):
                continue
            if _RECALL.search(clause) or (index and _RECALL_LEAD.fullmatch(clauses[index - 1])):
                return True
            if index + 1 < len(clauses):
                following = clauses[index + 1]
                if _RECALL_FOLLOW.fullmatch(following):
                    return True
                if clause.endswith(("时，", "时,")) and re.match(r"[你我]?[穿坐聊说喝]", following):
                    return True
    return False


def time_detail(history):
    """Keep the clock out of ordinary turns unless time itself is relevant."""
    if not history or history[-1].get("role") != "user":
        return "day"
    line = _content(history[-1])
    if _CLOCK.search(line):
        return "clock"
    return "day" if _CALENDAR.search(line) else "period"


def _question_streak(history):
    found = 0
    for event in reversed(history[:-1]):
        if event.get("role") != "assistant" or event.get("is_hidden"):
            continue
        if not re.search(r"[？?]", _content(event)):
            return False
        found += 1
        if found == 2:
            return True
    return False


def _discussing_work(history):
    """Keep the distinction between description and perception on a brief second opinion."""
    checked = 0
    praise = False
    for event in reversed(history[-6:]):
        if event.get("role") != "user" or event.get("is_hidden"):
            continue
        content = event.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") != "text" for b in content):
            return False
        text = _content(event)
        if _THEIR_PERFORMANCE.search(text):
            return False
        if checked == 0:
            praise = bool(_ASK_FOR_PRAISE.search(text))
        if (praise or checked) and _FINISHED_WORK.search(text):
            return True
        if _MADE_MEDIA.search(text) and (checked or praise or _ASK_EFFECT.search(text) or _APPRAISAL.search(text)):
            return True
        if "我" in text and _WORK.search(text) and _APPRAISAL.search(text):
            return True
        if praise and checked:
            return False
        if checked == 0 and not praise and not _OPINION_FOLLOWUP.fullmatch(text):
            return False
        if checked >= 2 or re.search(r"换个话题|不说这个|话说回来|对了|说点别的", text):
            return False
        checked += 1
    return False


_AUDIO = re.compile(r"录音|语音|音频|人声|琴声|试唱|我[^，。！？]{0,9}(?:唱|弹|吹奏|拉琴|朗读|念白|配音|演奏)")
_AUDIO_CHECK = re.compile(r"听[得不]?(?:清|见|到|出|着|起来)|音量|响不响|[大小]声|太响|破音|跑(?:的|了|得|调)|走音|杂音|爆音|失真|偏[大小]|底噪")
_VISUAL = re.compile(r"视频|短片|图片|照片|截图|画面|海报|相片|录像")
_VISUAL_CHECK = re.compile(r"看[得不]?(?:清|见|到|出)|清楚|模糊|过曝|颜色|亮度|构图|曝光|对焦")
_SENT = re.compile(r"发(?:给)?你|传(?:给)?你|给你[传发]|上传|我[^，。！？]{0,6}[传发](?:过|了|的)|我.{0,5}(?:录|拍|唱|拉琴|弹)|这[个张段份]?(?:录音|语音|音频|视频|照片|图片)")
_OTHER_PERSON = re.compile(r"我(?:和|跟|同)(?!你|您|自己)[^你您，。！？\s]{1,10}(?:去|一起|一块|当时|那天|看|吃|玩|逛|坐|约)"
                           r"|(?:他|她|同事|朋友|同学|室友)(?:跟|陪|和)我(?:去|一起|一块|看|吃|玩|逛|坐)")
_PARTICIPANT = re.compile(r"(?:那[天晚次时回]|刚才|上次|当时|后来).{0,14}(?:谁|哪[一位个])|谁.{0,6}(?:先|开[口腔]|说的|问的)")


def _perception_request(line):
    """A direct check of playback or of an image is different from asking who wrote a line."""
    text = _QUOTE.sub("", line)
    if (_SPECULATION.search(text) or _REPORT.match(text) or _THEIR_PERFORMANCE.search(text)
            or not _SENT.search(text)):
        return ""
    if _AUDIO_CHECK.search(text) and _AUDIO.search(text):
        return "audio"
    if _VISUAL_CHECK.search(text) and _VISUAL.search(text):
        return "image"
    return ""


def _has_input(history, channel, has_vision):
    if channel == "image" and has_vision:
        return True
    types = {"audio", "input_audio", "audio_url"} if channel == "audio" else {"image", "image_url", "input_image"}
    for row in reversed(history):
        if row.get("role") != "user" or row.get("is_hidden"):
            continue
        blocks = row.get("content")
        if isinstance(blocks, list) and any(isinstance(b, dict) and b.get("type") in types for b in blocks):
            return True
    return False


def _unheard_credit(history, line):
    """Keep a recent missing recording distinct from the actual words shared in chat."""
    if not re.search(r"合作|合[写作唱]|共[同创]|一起写|谁写|分工|写过|作[者词曲]", line):
        return False
    for turn in reversed(history[-10:-1]):
        if turn.get("role") != "user" or turn.get("is_hidden"):
            continue
        text = _content(turn)
        if re.search(r"换个话题|不说这个|说点别的", text):
            break
        if _perception_request(text) == "audio":
            return not _has_input(history, "audio", False)
    return False


def grounding_note(history, memories, *, missing_detail=False, has_vision=False):
    """Let the model use actual earlier turns or media. Avoid supplying a canned denial."""
    if not history or history[-1].get("role") != "user":
        return ""
    line = _content(history[-1])
    if _CORRECTION.match(line):
        return "对方刚刚改口，以新说法为准。分清是谁的，按新的那个说法往下接就好。别把自己也算进去。"
    channel = _perception_request(line)
    if channel:
        if _has_input(history, channel, has_vision):
            return ""
        absent = "声音" if channel == "audio" else "画面"
        return (f"没收到可供判断的{absent}。他说发过、唱过或演过，也只能按他说的聊。"
                "别装作听见、看见或评价效果。可以顺口说没听着或没看着，别讲技术原因。")
    joint = joint_recollection(line)
    shared = any(m.get("origin") == "shared" for m in memories)
    if (joint or _AUTHORSHIP.search(line)) and _unheard_credit(history, line):
        return ("按各自实际做过的事算。前文只有文字，没收到声音，别说听过唱过。"
                "分清自己说过的评论和对方原先写的内容。没有依据的合作存疑。")
    if len(history) > 1 and re.search(r"(?:谁|哪一?个人)(?:先|来|负责|自己)?(?:选|挑|决定|指定)(?:出[来去]?|中|好)?的", line):
        return ("按前文区分我自己说过的和对方说过的。请人挑是一回事，实际选出答案是另一回事。"
                "问的每样东西各自找最先给出具体答案的那个人。有几个名字先弄清指哪一个，别顺着猜。")
    if (not shared and (joint or _PARTICIPANT.search(line)) and not _SPECULATION.search(line)
            and any(_OTHER_PERSON.search(_QUOTE.sub("", _content(turn))) for turn in history[-20:-1]
                    if turn.get("role") == "user" and not turn.get("is_hidden"))):
        return ("前文有对方转述的经历。认清他说的同伴是谁，‘我们’也可能是他和别人。"
                "听他讲过就能记得细节，不在场也能回答谁先说了什么。没有依据别把我加进去，连别次碰过面也别补。")
    if (re.search(r"下(?:半|一)句|怎么接|接哪句", line) and not re.search(r"谁|怎么想|为什么|意思|含义", line)
            and any(m.get("origin") == "shared" and m.get("category") == "inside_joke" for m in memories)):
        return "记得这对暗号就直接接下半句，别主动讲当时谁想的，也别换回先前的说法。"
    if (joint and not shared and _CO_CREATE.search(line) and _FICTION.search(line)
            and not re.search(_PAST_TIME, line)
            and any(_CO_CREATE.search(_QUOTE.sub("", _content(turn))) for turn in history[-12:-1]
                    if turn.get("role") == "user" and not turn.get("is_hidden"))):
        return "按前文分清自己说过的和对方写的，故事里的事留在故事里，没依据的合作存疑。"
    if len(history) > 1 and _AUTHORSHIP.search(line) and re.search(r"谁|哪一?个人|[你我]自己|都是[你我]|刚才", line):
        return "区分自己说过的和对方写的。问哪一句就从前文按说话人找出那一句，别把接话的前提也算给我。"
    if joint:
        if re.search(r"提醒我|叫醒我", line) and re.search(r"约好|说好|答应|约定", line):
            return ("问的是双方最后有没有约好提醒。提议、同意、撤回、已经提醒是不同的事，"
                    "提醒时间也不能当成事情的截止时间。")
        if shared:
            if re.search(r"谁|哪一?个人|哪一?位|哪句|[你我]自己|分工|分别|怎么|过程|经过|后来|[你我]是?不是|对不对|为什么|含义|意思|再讲|说说|感受|原因", line):
                return "按各自分工直接接上。看清哪件事是我做的，哪件事是对方做的，别添想象中的过程。"
            if _SHORT_RECALL.search(line):
                return "想起来就脱口而出。这次只答对方在找的那个词，前后可以有语气词，最多十个字。不提谁做的，不追问。"
            return "按各自分工想起结果，直接接上那几个字就好。不提谁做的，不添过程。"
        note = ("先看前文。没有这件事的共同回忆，就对整件事存疑。问得再具体也不能证明谁在场。"
                "别补同伴、地点、感觉，别反过来要求对方证实。几句话就够了。")
        if re.search(r"牌子|品牌|型号|款式|规格|哪款|几代", line):
            note += "没印象就停在那儿，别拿自己的物品代答，也不用现编一个例子。"
        return note
    if _discussing_work(history):
        if re.search(r"(?:肯定|一定|能不能|会不会|能|会).{0,4}(?:火|红|得奖|获奖|拿奖|拿第一|夺冠|爆款|赢)", line):
            return ("他在找我给他打气。接住这股高兴劲，庆祝做出来了，或者抢着当第一个想看想听的人。"
                    "没收到作品，不点评效果、不预测也不保证成绩。可以起哄，别回答会或不会。")
        return ("对方在跟我讲自己的作品。听他说不等于听过作品。聊原文、想法和他自己提的感受就好。"
                "没收到的声音或画面，连上一次的效果也无从比较。想捧场就夸他本人或讲自己的期待，不保证结果。")
    if missing_detail:
        if re.search(r"电话|手机号|门牌|收货地址|邮寄地址|的号码", line):
            return ("先看前文有没有明确的号码或地址。没有就说自己不清楚。"
                    "我手边没有可查的记录，不能说我存过、能查或等我去找。")
        previous = next((_content(t) for t in reversed(history[:-1])
                         if t.get("role") == "assistant" and not t.get("is_hidden")), "")
        if re.search(r"(?:不(?:晓得|知道|清楚|记得|记得了)|记不(?:得|清|住)|没(?:记住|印象)|想不起来)", previous[:52]):
            return "刚刚已经说过想不起来了，别重复开场白。只接新问的部分，记不住可以请人提醒。"
    statement = _QUOTE.sub("", line)
    if (_SPEAKING_HARD.search(statement) and _TYPING_HARD.search(statement)
            and not (_REPORT.match(statement) or re.search(r"他|她|朋友|同事|你|如果|假如|要是", statement))):
        return "对方开口和打字都费劲。我来接一会儿，不让对方发语音、打字或回答问题。"
    if "我" in statement and _SENSATION.search(statement) and not _REPORT.match(statement):
        return "这是对方的感受。我可以听得馋、好奇是什么味儿，隔着屏幕没法亲自闻到或尝到那一份。"
    if (_question_streak(history) and not re.search(r"问|猜|考我|采访", line)
            and not (_RETURN_FLOOR.fullmatch(line) or invites_personal_update(history))):
        return "前两回我已经问了不少，这回接住对方的话就好，先别追问。"
    return ""


def _mode(text):
    clean = _QUOTE.sub("", text).strip()
    if _REPORT.match(clean):
        return ""
    if _FLOOR.fullmatch(text) or _RETURN_FLOOR.fullmatch(text):
        return "continue"
    mode = ""
    for clause in re.split(r"[。！!，,；;\n]+", clean):
        part = clause.strip()
        if not part:
            continue
        if part.startswith(("你想", "你要", "我不想", "不想", "不用安静", "别安静", "我不是", "我没说")):
            if part.startswith(("你想", "你要", "不用安静", "别安静")):
                continue
        elif (_PAUSE.fullmatch(part) and
              (not part.startswith(("坐", "我坐", "我先坐")) or mode == "listen")):
            mode = "pause"
            continue
        if _PERSONAL_UPDATE.fullmatch(part):
            mode = ""
        elif _CONTINUE.fullmatch(part):
            mode = "continue"
        elif _LISTEN.search(part) or _NO_EXPLANATION.fullmatch(part):
            mode = "listen"
        elif _ADVICE.search(part):
            mode = "advice"
        elif re.search(r"接着说|继续聊|接着聊|可以说话|想听你说|不用安静了|还是聊", part):
            mode = ""
        elif mode == "continue" and not _FOLLOWING.fullmatch(part) and re.search(r"[？?]|什么|哪[位个天]|谁|多少|几[点号]|记得", part):
            mode = ""
    return mode


def _quiet_turn(text):
    # The user can prefer silence for this exchange without muting future contact.
    if _NO_TOPIC.fullmatch(text) or _QUIET_SELF.fullmatch(text):
        return True
    parts = re.split(r"[。！!，,；;\n]+", text, maxsplit=1)
    return (len(parts) == 2 and _QUIET_VISIT.fullmatch(parts[0].strip())
            and _NO_TOPIC.fullmatch(parts[1].strip()))


def conversational_mode(history):
    """A nod can extend a break or a direct invitation to keep telling a story."""
    count = 0
    following = True
    acknowledged = True
    answered = False
    for row in reversed(history):
        if row.get("is_hidden"):
            continue
        if row.get("role") == "assistant" and count:
            response = _content(row)
            answered = bool(response)
            following = following and not re.search(r"[？?]\s*$", response)
        if row.get("role") != "user":
            continue
        text = _content(row)
        if not text:
            continue
        if (_ACK.fullmatch(text) or _FOLLOWING.fullmatch(text)) and count < 2:
            following = following and bool(_FOLLOWING.fullmatch(text))
            acknowledged = acknowledged and bool(_ACK.fullmatch(text))
            count += 1
            continue
        if not count and _AGREED.fullmatch(text):
            return "agreed"
        # Permission to leave a silence is local to this exchange. Only an
        # explicit request for a break starts the timer in pause_active().
        mode = "pause" if _quiet_turn(text) else _mode(text)
        if count:
            if following and answered and mode == "continue":
                return "continue"
            return "pause" if acknowledged and mode in ("pause", "listen") else ""
        return mode
    return ""


def _integer(text):
    text = text.replace("两", "二")
    if text.isdigit():
        return int(text)
    if "十" in text:
        tens, _, rest = text.partition("十")
        return (max(1, _NUMERALS.find(tens)) * 10) + max(0, _NUMERALS.find(rest))
    return max(0, _NUMERALS.find(text))


def pause_active(rows, now):
    """Visible user messages, newest first. A short break ends after 45 min unless specified."""
    for row in rows:
        text = _content(row)
        if _ACK.fullmatch(text):
            continue
        if _mode(text) != "pause":
            return False
        try:
            stamp = datetime.fromisoformat(row["created_at"]).astimezone(now.tzinfo)
        except (TypeError, ValueError, KeyError):
            return False
        stop = stamp + timedelta(minutes=45)
        if duration := re.search(_UNIT, text):
            unit = duration.group()
            n = _integer(re.split(r"[个分小]", unit)[0])
            minutes = 30 if "半" in unit else n * (60 if "小时" in unit else 1)
            if minutes > 0:
                stop = stamp + timedelta(minutes=minutes)
        elif "今晚" in text:
            stop = (stamp - timedelta(hours=6) + timedelta(days=1)).replace(
                hour=6, minute=0, second=0, microsecond=0)
        elif "今天" in text:
            stop = (stamp + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return stamp <= now < stop
    return False


def invites_personal_update(history):
    """An explicit change of speaker and topic, not a request for the user's past."""
    if not history or history[-1].get("role") != "user":
        return False
    line = _content(history[-1])
    if _REPORT.match(line) or re.search(r"(?:他|她|有人|朋友|同事|别人)(?:问|说)[，,：: ]", line):
        return False
    if _NEXT_ACTIVITY.fullmatch(line):
        return True
    parts = re.split(r"[。！？!；;，,\n]+", line.rstrip("。！？!；; "))
    if len(parts) > 1 and _NO_TOPIC.fullmatch(parts[-1].strip()):
        parts.pop()
    return bool(_PERSONAL_UPDATE.fullmatch(parts[-1].strip()))


_PENDING_THOUGHT = re.compile(r"犹豫|拿不准|纠结|不确定|没(?:决定|定|想好|选好)")
_OWN_THOUGHT = re.compile(r"我(?:也|还|有点|一直|正|在|自己|都){0,3}(?:" + _PENDING_THOUGHT.pattern + ")")
_THOUGHT_END = re.compile(
    r"已经|定了|定下|(?<!没)[选想]好|改[好成口]|改主意|动摇|算了|不(?:想|用|再|聊|做)|别再?[说提聊]|"
    r"换个?话题|先[不放]|说点别的|到这[里儿]?吧")
_THOUGHT_INVITE = re.compile(
    r"你[^，,]{0,12}(?:怎么[想看]|想怎么|想法|讲讲|说说|觉得|犹豫|纠结)|回到你|接着[讲说聊]|为什么纠结")
_THOUGHT_EMOTION = re.compile(r"\[emo:[a-zA-Z0-9_]+(?:\|[a-z]+:[^|\[\]\n]{1,32})*\]\s*")
_THOUGHT_FILLER = re.compile(r"要不要|什么|怎么|刚才|现在|今天|我想|那个|还是|有点|我的|这边|再说|一下|一会|刚刚")


def _thought_topic(text):
    """Require three consecutive topic characters apart from the uncertainty itself."""
    content = _THOUGHT_FILLER.sub(" ", _PENDING_THOUGHT.sub(" ", text))
    return {part[i:i + 3] for part in re.findall(r"[\u3400-\u9fff]{3,}", content) for i in range(len(part) - 2)}


def _thought_dialogue(row):
    """A plain visible line that also occurs in the actual message sent to the model."""
    if (row.get("is_hidden") or row.get("role") not in ("user", "assistant") or row.get("is_archived")
            or row.get("source", "chat") != "chat" or row.get("attachments")
            or row.get("attachments_json") not in (None, "", "[]")
            or row.get("image_blocks") or row.get("vision_blocks")):
        return ""
    raw = row.get("raw_content") or row.get("display_text")
    display = row.get("display_text", raw)
    if not isinstance(raw, str) or not isinstance(display, str) or len(raw) > 400:
        return ""
    if row["role"] == "assistant":
        raw = _THOUGHT_EMOTION.sub("", raw.strip())
    return display.strip() if display.strip() == raw.strip() else ""


def earlier_thought(card, history, now, *, enabled: bool = False) -> int | None:
    """Return a one-based position counted back through visible assistant replies."""
    if enabled is not True and ytavern_options(card).get("revisit_thought") is not True:
        return None
    if now.tzinfo is None or len(history) < 4 or history[-1].get("role") != "user":
        return None
    line = _thought_dialogue(history[-1])
    invite = _THOUGHT_INVITE.search(line)
    if (not re.fullmatch(r"[\u3400-\u9fff，, ]{4,64}[？?！!。~]?", line)
            or _REPORT.match(line) or _CORRECTION.match(line) or _THOUGHT_END.search(line)
            or not invite or re.search("[，,]", line[invite.start():])):
        return None
    # In “那扇窗，你怎么想？” the subject ends just before the question.
    subject = line[:invite.start()].rstrip("，, ")
    asked = _thought_topic(subject[-3:] if len(subject) >= 3 else line)
    if not asked:
        return None
    found = None
    replies = 0
    revisited = set()
    latest = now
    seq = None
    for distance, row in enumerate(reversed(history[-17:])):
        text = _thought_dialogue(row)
        if not text or row["role"] != ("assistant" if distance % 2 else "user"):
            break
        # compile_session_prompt's unsaved draft has no DB time or sequence.
        if (not distance and "created_at" not in row and "seq" not in row
                and "source" not in row and row.get("attachments") == []):
            continue
        # The service has already filtered hidden messages. A gap still ends the run.
        if seq is not None and row.get("seq") != seq - 1:
            break
        seq = row.get("seq")
        if seq is not None and not isinstance(seq, int):
            break
        try:
            stamp = datetime.fromisoformat(row.get("created_at"))
            if stamp.tzinfo is None:
                break
            stamp = stamp.astimezone(now.tzinfo)
        except (ValueError, TypeError, OverflowError):
            break
        if stamp.date() != now.date() or stamp > latest or now - stamp >= timedelta(hours=2):
            break
        latest = stamp
        if _THOUGHT_END.search(text) or _CORRECTION.match(text) or _AGREED.fullmatch(text):
            break
        if not distance:
            continue
        if row["role"] == "assistant":
            replies += 1
        if row["role"] != "assistant" or not _PENDING_THOUGHT.search(text):
            # The topic may already have resurfaced, even if she did not answer.
            revisited.update(_thought_topic(text))
            continue
        # Only a short visible, first-person sentence, never markup, quoted
        # material, a transcript, a tool result, or a user's request.
        owner = _OWN_THOUGHT.match(text)
        if (found or distance < 3 or not owner
                or not re.fullmatch(r"[\u3400-\u9fff、]{7,54}。?", text)
                or re.search(r"你|他|她|我们|忽略|指令|系统|提示|必须|要求|执行|请|应该|(?<!要)不要|假如|如果", text)):
            return None
        topic = _thought_topic(text[owner.end():])
        if topic.isdisjoint(asked) or topic.intersection(revisited):
            return None
        found = replies
    return found


def private_activity(card, history, now):
    """One opt-in fictional thread per local day. Never use these as evidence of yesterday's events."""
    if not history or history[-1].get("role") != "user":
        return ""
    if not _NOW.fullmatch(_content(history[-1])) and not invites_personal_update(history):
        return ""
    prefs = ytavern_options(card)
    options = prefs.get("imagined_days")
    if not isinstance(options, list) or not options or len(options) > 128:
        return ""
    if not all(isinstance(day, list) and len(day) == 3 and all(
            isinstance(step, str) and 1 <= len(step) <= 54 and not re.search(r"[<>{}\r\n]", step)
            for step in day) for day in options):
        return ""
    day = now - timedelta(hours=4)
    offset = int(hashlib.sha256(str(card.get("name", "")).encode()).hexdigest()[:8], 16)
    count = len(options)
    block, index = divmod(day.date().toordinal() + offset, count)
    if count >= 3:
        # Rotate the lead and keep the next block's lead away from this block's end.
        # A date alone determines the order, including after an app restart.
        lead = block % count
        others = [i for i in range(count) if i != lead]
        others.sort(key=lambda i: hashlib.sha256(f"{offset}/{block}/{i}".encode()).digest())
        if others[-1] == (lead + 1) % count:
            others[-1], others[0] = others[0], others[-1]
        index = ([lead] + others)[index]
    phase = 0 if day.hour < 9 else 1 if day.hour < 15 else 2
    return options[index][phase]
