"""Recognize explicit requests for a value that must appear in the recalled text."""
import re


_NUMBER = r"[0-9零〇一二两三四五六七八九十百千万]+"
_PHONE_NUMBER = r"(?<!\d)(?:\+?\d{1,4}[\s-]?)?(?:\(\d{2,4}\)[\s-]?)?\d(?:[\s-]?\d){6,13}(?!\d)"
_ISO_DATE = r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
_NAME = (r"(?:名叫|名为|名字[是叫]|叫|姓|[起取](?:了(?:一?个)?|的)?名字?[是为叫]?)"
         r'(?:作|做)?\s*[“「《"]?'
         r"(?!什么|多少|啥|不知|不详|不出|声|喊|醒|起来|字|的|还没|没有|为|叫|作|做|了[吗没嘛]|还未)[\w·]+")
# A date on the storage row or words in the search summary are not part of the spoken memory.
_FACTS = tuple((re.compile(question), re.compile(value, re.I)) for question, value in (
    (r"多少钱|价格(?:是|为)?多少|花了多少(?:钱|元)",
     rf"(?:[¥￥$]\s*\d|{_NUMBER}(?:[.,点]{_NUMBER})?\s*(?:块钱|元|圆|美元|欧元|[块角毛](?=[，。！？;；,.!?\s]|$)))"),
    (r"星期几|周几|礼拜几|(?:周|星期|礼拜)(?:里|中)?的?哪一天", rf"(?:(?:周|星期|礼拜)[一二三四五六日天]|{_ISO_DATE})"),
    (r"几点(?:钟|半|开始|结束|出发|到|见|来|走|上|下|开|关|起|睡|碰|去|来着|[?？。，\s]|$)",
     rf"(?:{_NUMBER}点(?:[0-5]?\d分|(?!\d))|[0-2]?\d[:：][0-5]\d)"),
    (r"几月(?!几[号日])", rf"(?:{_NUMBER}月|{_ISO_DATE})"),
    (r"几号|几日|哪天(?:上午|下午|晚上)|日期是(?:什么|多少)", rf"(?:{_NUMBER}(?:日|号)|{_ISO_DATE})"),
    (r"(?:什么|哪个|哪款)型号|型号(?:具体|到底)?(?:是)?(?:什么|多少)",
     r"(?:[a-z]+[ -]?\d[\w.-]*|型号(?:是|为|叫|写着)\s*(?!什么|多少|未知|不详)[\w-]+)"),
    (r"门牌号(?:码)?(?:是)?多少",
     rf"(?:{_NUMBER}\s*(?:号|室)|门牌(?:上)?(?:写着|是|为)\s*{_NUMBER})"),
    (r"几路(?:公交|车)|公交车是几路", rf"{_NUMBER}\s*路"),
    (r"第?几排", rf"{_NUMBER}\s*排"),
    (r"座位号(?:码)?(?:是)?(?:多少|什么)|第?几座",
     rf"(?:{_NUMBER}\s*(?:座|号位)|座位号?(?:是|为)?\s*[a-z]?{_NUMBER})"),
    (r"哪条(?:街|路|巷)|(?:收货|邮寄|具体)地址是(?:什么|哪里)",
     r"(?:^|[在到是为，：“])\s*(?![这那哪一]条|附近)[\w·-]{1,12}(?:街|路|巷|大道)"),
    (r"(?:电话(?:号(?:码)?)?|手机号(?:码)?)(?:是|为)?(?:多少|什么|啥)"
     r"|(?:记得|记不记得|知道|晓得|有|存了)[^，。！？?]{0,12}(?:电话号码|手机号(?:码)?)(?:吗|么|没|[？?]|$)",
     _PHONE_NUMBER),
    (r"的号码(?:是|为)?(?:多少|什么|啥)",
     rf"{_PHONE_NUMBER}|(?:号码|编号)(?:是|为|写着)?\s*{_NUMBER}|{_NUMBER}号(?:球衣|队员|选手|牌)"),
    (r"叫什么(?:名字)?|(?:名字|姓名)(?:到底|究竟)?是(?:什么|谁)|姓什么",
     _NAME +
     r"|(?:是|由|跟着)\s*[\u4e00-\u9fff]{1,3}(?:老师|师傅|医生|教练)"
     r"|(?:^|[，。：“])(?!(?:向导|导游|老师|教练|同学|我们|那位|这位))[\u4e00-\u9fff]{2,4}(?:带领我们|担任向导|负责带队)"),
))


_AMOUNT = rf"(?:{_NUMBER}(?:[.点]{_NUMBER})?|半)\s*"
_MASS = r"(?:公斤|千克|市斤|斤|克|kg|g(?![a-z]))"
_LENGTH = r"(?:毫米|厘米|公分|分米|千米|公里|米|mm|cm|km|m(?![a-z]))"
_CAPACITY = r"(?:毫升|公升|升|ml|l(?![a-z]))"
_TIME_SPAN = r"(?:个?半?小时|分钟|秒钟?|刻钟|天|个?月|年)"
_DURATION = r"(?:时长|用时|耗时|历时|持续|用了|花了|放了|花费|需要)"
_END = r"(?=了?(?:来着|啊|呀|呢|吗|[?？。，\s]|$))"
_MEASUREMENTS = (
    (re.compile(rf"(?:体重|重量|净重)(?:是|有|为)?(?:多少|几|多重)|多重{_END}|(?:多少|几)\s*{_MASS}", re.I),
     r"体重|重量|净重|重|称重|称了", _MASS),
    (re.compile(rf"容量(?:是|有|为)?(?:多少|几|多大)|(?:多少|几)\s*{_CAPACITY}", re.I),
     r"容量|能装|装了", _CAPACITY),
    (re.compile(r"多远|(?:几|多少)(?:公里|千米)|距离(?:是|有|为)?多少"),
     r"距离|路程|全长|相距", _LENGTH),
    (re.compile(rf"{_DURATION}(?:是|有|为)?(?:多久|多长时间|多少{_END}|(?:多少|几){_TIME_SPAN})"
                r"|多长时间|(?:几|多少)(?:分钟|个?小时|秒钟?)"),
     _DURATION, _TIME_SPAN),
)
_DIMENSION = re.compile(
    r"(直径|半径|口径|身高|[宽长高厚深]度)(?:是|有|为)?(?:多少|几|多[大宽长高厚深])"
    rf"|多([宽长高厚深]){_END}|([宽长高厚深])(?:几|多少)\s*{_LENGTH}", re.I)
_COLOR = re.compile(r"(?:什么|啥|哪种)颜色|颜色(?:是|为)?(?:什么|啥)")
_AVOID_NAME = re.compile(r"我(?:曾经|以前|一直|说过|最|很|特别|比较){0,3}(?:不喜欢|不想|讨厌|介意|怕)"
                         r"[^，。！?？]{0,15}(?:称呼|绰号|昵称|别名|外号|叫法)")
_NAME_BOUNDARY = re.compile(
    r"(?:不想|不喜欢|讨厌|怕|别|不要|介意)[^，。！？；]{0,10}(?:叫|称呼|喊)[你我](?!们)"
    r"|(?:让我|请我|以后)(?:以后|再也)?(?:别|不要)(?:再|这么|这样){0,2}(?:叫|喊|称呼)")
_ASSIGNEE = re.compile(r"谁(?:来)?(?:是|当|做|担任|负责)([\u4e00-\u9fff]{2,7}?)(?:来着|呢|呀|啊|[？?。，,]|$)"
                       r"|(?:^|[，,？?。])\s*([\u4e00-\u9fff]{2,7}?)是谁")
_CREATED_NAME = re.compile(r'(?:[取起]的?名字?(?:是|叫|为)?|名叫|叫做)\s*[“「《"]?([\w·]{2,15})(?=[”」》"，。！？；、,;!?]|$)')


def asks_about_avoided_name(question):
    return (_AVOID_NAME.search(question) and not re.search(r"(?:给你|给他|给她|[叫喊]你)", question)
            and re.search(r"什么|哪个|哪种|哪一|记得|还记|记不记|忘了|啥", question))


def mentions_name_boundary(text):
    return _NAME_BOUNDARY.search(text)


def partner_assignment(question, naming_text):
    """Link a second role question only to a positively named creation."""
    if "谁" not in question or not re.search(r"叫什么|名字(?:到底|究竟)?是", question):
        return None
    match = _ASSIGNEE.search(question)
    names = set(_CREATED_NAME.findall(naming_text))
    if not match or len(names) != 1:
        return None
    role = match[1] or match[2]
    name = names.pop()
    return re.compile(rf"{re.escape(name)}[^。！？]{{0,38}}[你我](?:来)?(?:当|做|是|担任|负责){role}(?![\w])")

_HUE = r"(?:[浅深淡亮暗米天湖草粉银]?[红橙黄绿青蓝紫黑白灰粉棕褐金银]色?|透明)"
_LINK = r"(?:的|有|是|为|约|大概|差不多|只有|才|现在|今天|昨天|上周|上次|当时|最近|目前|已经|：|:|\s)"


def _subject(prefix, terms):
    # Reuse the last noun-sized token before the question. Single characters
    # such as 猫 may have been omitted by full-text search.
    prefix = re.sub(r"(?:的|有|是|其实|实际上|究竟|到底|具体|大概|现在|上次|当时|最近|目前|\s)+$", "", prefix[-40:].casefold())
    if not prefix or prefix.endswith(("它", "他", "她", "我", "你", "那只", "这个", "那个")):
        return ""
    return re.escape(max((t for t in terms if prefix.endswith(t)), key=len, default=prefix[-1]))


def requested_values(text, terms=()):
    values = []
    for question, value in _FACTS:
        if not (match := question.search(text)):
            continue
        if match.group().startswith(("叫什么", "姓什么", "名字", "姓名")):
            before = re.sub(r"[起取定]的(?:那个)?$", "", text[:match.start()])
            subject = _subject(before, terms)
            if subject:
                # A name elsewhere in the note may belong to a different person or object.
                # A titled creation can also name itself, e.g. 一份“山风周刊”.
                titled = ""
                if (len(subject) >= 2 and re.search(r"编|创办|取名|起名|创作|设计|成立", text[:match.start()])
                        and re.search(r"台|公司|店|社团|乐队|组合|小组|俱乐部|报|刊|杂志|工作室|公园|剧场|学校", subject)):
                    titled = rf'|[“「《"][\w·]{{1,12}}{subject}[”」》"]'
                    # In prose the created name may be unquoted. Require the act of
                    # creation, a distinctive stem and an assignment in the same sentence.
                    titled += (rf"|(?:编|创办|开|成立|创作|设计|做)[^。；！？\n]{{0,24}}的"
                               rf"[^的，。！？；、\s]{{2,6}}{subject}[，,；]\s*[你我](?:来)?(?:当(?!时)|负责|扮演|担任)")
                value = re.compile(rf"{subject}{_LINK}{{0,4}}(?:{value.pattern})|"
                                   rf"{subject}(?:定下?|取|起)了?名字[，,]\s*(?:最后定下来)?{_NAME}|"
                                   rf"{subject}[，,]\s*(?:(?:并|你|我|我们)?[给把为][它他她])?{_NAME}|"
                                   r"(?:^|[，。：“])[\u4e00-\u9fff]{2,4}(?:带领我们|担任向导|负责带队)" + titled, re.I)
        values.append(value)
    # Restrict intervening words so a different object's weight (e.g. food
    # bought for a pet) cannot be used as the subject's own weight.
    for question, attribute, unit in _MEASUREMENTS:
        match = question.search(text)
        if not match:
            continue
        subject = _subject(text[:match.start()], terms)
        values.append(re.compile(
            rf"{subject}{_LINK}{{0,4}}(?:(?:{attribute}){_LINK}{{0,3}})?{_AMOUNT}{unit}", re.I))
    if match := _DIMENSION.search(text):
        subject = _subject(text[:match.start()], terms)
        dimension = next(group for group in match.groups() if group)
        if dimension.endswith("度") or len(dimension) == 1:
            dimension = dimension[0] + "度?"
        values.append(re.compile(
            rf"{subject}{_LINK}{{0,4}}{dimension}{_LINK}{{0,3}}{_AMOUNT}{_LENGTH}", re.I))
    if match := _COLOR.search(text):
        before = text[:match.start()]
        subject = _subject(before, terms)
        cover = ""
        if re.search(r"封[面皮](?:的|是|到底|究竟|具体|\s)*$", before):
            subject = r"(?:封面|封皮)"
        elif subject.endswith("册"):
            # Segmenters may split the final 册 from the title. A blue-cover
            # catalogue is colour evidence, but a different album beside it is not.
            prefix = re.sub(r"(?:的|是|到底|究竟|具体|\s)+$", "", before)
            if subject == "册" and prefix.endswith("册"):
                stem = max((word for word in terms if prefix[:-1].endswith(word)), key=len, default="")
                subject = re.escape(stem) + subject
            if len(subject) > 1:
                cover = rf"|{_HUE}封[皮面]的?{subject}"
        # Bare colours need a boundary. In particular 银行 and 金属 are not colour evidence.
        modifier = r"(?:其实|实际上|原来|本来|选的是|定为|选用|选了)?"
        end = r"(?<=色)|(?=[的了呀啊呢吧，。、：；！？,.;!?\s]|$)"
        values.append(re.compile(rf"{subject}(?:的?颜色)?{modifier}{_LINK}{{0,3}}{_HUE}(?:{end})"
                                 rf"|{_HUE}的?{subject}" + cover, re.I))
    return tuple(values)
