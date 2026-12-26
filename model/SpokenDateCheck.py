"""Conservative, local preflight for time-sensitive spoken scripts."""
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import cache
import re
import unicodedata


@dataclass(frozen=True)
class _Locale:
    opening: str
    cutoff: str
    months: str
    weekdays: str


_LOCALES = {
    "zh": _Locale(r"今天是|今日是|今天的日期是", r"(?:报名|提交|领取|活动)?(?:截止日期(?:是|为)?|截止(?:到|至|于)?|截至)", "", "星期一 星期二 星期三 星期四 星期五 星期六 星期日"),
    "sk": _Locale(r"dnes\s+je", r"uzávierka(?:\s+je)?|termín(?:\s+je)?|najneskôr\s+do|prihláste\s+sa\s+do", "januára februára marca apríla mája júna júla augusta septembra októbra novembra decembra", "pondelok utorok stredu štvrtok piatok sobotu nedeľu"),
    "cs": _Locale(r"dnes\s+je", r"uzávěrka(?:\s+je)?|termín(?:\s+je)?|nejpozději\s+do|přihlaste\s+se\s+do", "ledna února března dubna května června července srpna září října listopadu prosince", "pondělí úterý středa čtvrtek pátek sobota neděle"),
    "pl": _Locale(r"dzisiaj\s+jest|dziś\s+jest|mamy\s+dzisiaj", r"termin(?:\s+zgłoszeń)?(?:\s+to)?|najpóźniej\s+do", "stycznia lutego marca kwietnia maja czerwca lipca sierpnia września października listopada grudnia", "poniedziałek wtorek środa czwartek piątek sobota niedziela"),
    "en": _Locale(r"today\s+is|today(?:'|’)s\s+date\s+is", r"(?:the\s+)?(?:registration\s+|submission\s+)?deadline(?:\s+is)?|no\s+later\s+than|(?:register|submit|apply)\s+by", "January February March April May June July August September October November December", "Monday Tuesday Wednesday Thursday Friday Saturday Sunday"),
    "de": _Locale(r"heute\s+ist(?:\s+der)?", r"anmeldeschluss(?:\s+ist(?:\s+der)?)?|frist(?:\s+ist)?|spätestens\s+am", "Januar Februar März April Mai Juni Juli August September Oktober November Dezember", "Montag Dienstag Mittwoch Donnerstag Freitag Samstag Sonntag"),
    "fr": _Locale(r"aujourd['’]hui,?\s+(?:c['’]est|nous\s+sommes)\s+(?:le\s+)?", r"date\s+limite(?:\s+d['’]inscription)?(?:\s*[:：]|\s+le)?|au\s+plus\s+tard\s+le", "janvier février mars avril mai juin juillet août septembre octobre novembre décembre", "lundi mardi mercredi jeudi vendredi samedi dimanche"),
    "es": _Locale(r"hoy\s+(?:es|estamos\s+a)(?:\s+el)?", r"fecha\s+límite(?:\s+de\s+inscripción)?(?:\s+es)?|a\s+más\s+tardar\s+el", "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre", "lunes martes miércoles jueves viernes sábado domingo"),
    "it": _Locale(r"oggi\s+[èe](?:\s+il)?", r"scadenza(?:\s+[èe])?|entro\s+il", "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre", "lunedì martedì mercoledì giovedì venerdì sabato domenica"),
    "pt": _Locale(r"hoje\s+[ée]", r"prazo(?:\s+de\s+inscrição)?(?:\s+[ée])?|data\s+limite(?:\s+[ée])?", "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro", "segunda-feira terça-feira quarta-feira quinta-feira sexta-feira sábado domingo"),
    "ru": _Locale(r"сегодня(?:\s+[—–-])?", r"крайний\s+срок(?:\s+[—–-])?|не\s+позднее", "января февраля марта апреля мая июня июля августа сентября октября ноября декабря", "понедельник вторник среда четверг пятница суббота воскресенье"),
}

_DIGITS = "零一二三四五六七八九"
_CJK_NUMBER = r"[0-9０-９零〇一二两兩三四五六七八九十]{1,4}"
_ISO = re.compile(r"(?P<year>\d{4})(?P<sep>[-/.])(?P<month>\d{1,2})(?P=sep)(?P<day>\d{1,2})(?!\d|[-/]\d)")
_CHINESE = re.compile(rf"(?:(?P<year>{_CJK_NUMBER})年\s*)?(?P<month>{_CJK_NUMBER})月\s*(?P<day>{_CJK_NUMBER})[日号號]")
_NUMERIC = re.compile(r"(?P<first>\d{1,2})(?P<sep>[/.\-])(?P<second>\d{1,2})(?:(?P=sep)[ \t]*(?P<year>\d{4})|\.(?:[ \t]+)(?P<dot_year>\d{4}))?(?!\d|[-/]\d|\.\d)")
_CLOCK = re.compile(r"^[ \t]*(?:[,，]\s*)?(?:(?:at|o|v|um|alle|às|a las|à|в)[ \t]+)?(?P<period>上午|下午|晚上|早上)?[ \t]*(?P<h>\d{1,2})(?:[:：](?P<m>\d{2})|[点點时時](?:\s*(?P<cn_min>\d{1,2})分)?)")
_RELATIVE_CLOCK_ZH = re.compile(r"^\s*(?:今天|今日|今晚)(?P<clock>(?:(?:上午|下午|晚上|早上)\s*)?" + _CJK_NUMBER + r"[点點时時](?:\s*" + _CJK_NUMBER + r"分)?)")
_CJK_CLOCK = re.compile(rf"(?P<period>上午|下午|晚上|早上)?\s*(?P<h>{_CJK_NUMBER})[点點时時](?:\s*(?P<cn_min>{_CJK_NUMBER})分)?")
_BOUNDARY = r"(?:^|(?<=[。！？.!?\n]))[ \t]*"
_DATE_COLUMNS = {"计划发布日期", "预计发布日期", "发布日期", "计划发布时间", "发布时间",
                 "publishdate", "publishon", "scheduledpublishdate", "scheduledpublishat"}
_ZH_COLUMNS = {"中文台词", "中文文案", "中文正文", "中文口播", "口播中文台词", "中文对照",
               "中文", "taskaudiotextzh", "chinesescript", "chinesetranscript"}


@dataclass(frozen=True)
class DateIssue:
    message: str
    start: int = 0
    end: int = 0
    original: str = ""
    replacement: str | None = None


@dataclass(frozen=True)
class ScriptDateReview:
    reference: date
    issues: tuple[DateIssue, ...]
    corrected_text: str | None = None
    corrected_chinese: str | None = None


@dataclass(frozen=True)
class _Finding:
    kind: str
    value: date | int | None
    start: int
    end: int
    replacement: str | None = None
    clock: time | None = None


def _number(text):
    if text.isdecimal():
        return int(text)
    text = text.replace("〇", "零").replace("两", "二").replace("兩", "二")
    if "十" in text:
        left, right = text.split("十", 1)
        return 10 * (_DIGITS.index(left) if left else 1) + (_DIGITS.index(right) if right else 0)
    return int("".join(str(_DIGITS.index(ch)) for ch in text))


def _styled_number(value, original, *, year=False):
    if _number(original) == value:
        return original
    if original.isdecimal():
        result = str(value).zfill(len(original))
        return result.translate(str.maketrans("0123456789", "０１２３４５６７８９")) if original[0] in "０１２３４５６７８９" else result
    if year:
        zero = "〇" if "〇" in original else "零"
        return "".join(_DIGITS[int(digit)] if digit != "0" else zero for digit in str(value))
    tens, ones = divmod(value, 10)
    return (_DIGITS[tens] if tens > 1 else "") + "十" + (_DIGITS[ones] if ones else "") if tens else _DIGITS[ones]


def _case_like(new, old):
    return new.upper() if old.isupper() else new.capitalize() if old[:1].isupper() else new


def _local_header(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(value)).casefold())


def _explicit_fields(task, attr, columns):
    value = getattr(task, attr, None)
    if value is not None and str(value).strip():
        return (str(value).strip(),)
    raw = getattr(task, "raw", None)
    if not isinstance(raw, dict):
        return ()
    return tuple(dict.fromkeys(str(value).strip() for key, value in raw.items()
                               if _local_header(key) in columns and str(value or "").strip()))


def date_context_snapshot(task):
    raw = getattr(task, "raw", None)
    raw = raw if isinstance(raw, dict) else {}
    return {
        "task_publish_date": str(getattr(task, "task_publish_date", "") or ""),
        "task_audio_text_zh": str(getattr(task, "task_audio_text_zh", "") or ""),
        "raw": {key: str(value or "") for key, value in raw.items()
                if _local_header(key) in _DATE_COLUMNS | _ZH_COLUMNS},
    }


def _parse_publish_date(value):
    value = unicodedata.normalize("NFKC", value)
    try:
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return date.fromisoformat(value)
            parsed = datetime.fromisoformat(value)
            return (parsed.astimezone() if parsed.tzinfo is not None else parsed).date()
        except ValueError:
            match = _ISO.fullmatch(value) or _CHINESE.fullmatch(value)
            if match and match["year"]:
                return date(*(_number(match[group]) for group in ("year", "month", "day")))
    except ValueError:
        pass
    return None


def _publish_clock(value, reference):
    text = unicodedata.normalize("NFKC", value)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if not re.search(r"\d{1,2}:\d{2}", text):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.time() if parsed.date() == reference else None


def _calendar_date(year, month, day, reference):
    if year is not None:
        return date(year, month, day)
    # For a yearless spoken date use the surrounding calendar occurrence,
    # including the year boundary. Do not silently "fix" invalid dates.
    values = []
    for candidate in (reference.year, reference.year - 1, reference.year + 1):
        try:
            values.append(date(candidate, month, day))
        except ValueError:
            pass
    if not values:
        raise ValueError("Invalid day")
    return min(values, key=lambda value: abs((value - reference).days))


@cache
def _month_names(code):
    words = _LOCALES[code].months.split()
    result = {word.casefold(): (index, word) for index, word in enumerate(words, 1)}
    if code == "en":
        result.update({word[:3].casefold(): (index, word[:3]) for index, word in enumerate(words, 1)})
        result["sept"] = (9, "Sept")
    if code == "sk":
        result.update({word: (index, words[index - 1]) for index, word in enumerate(
            "január február marec apríl máj jún júl august september október november december".split(), 1)})
    return result


def _alternatives(values):
    return "|".join(re.escape(value) for value in sorted(values, key=len, reverse=True))


def _opening_rules(code):
    spec = _LOCALES[code]
    # No currency/decimals/IDs by themselves: inspect only recognized
    # clauses, never every numeric token in a script.
    return (
        re.compile(_BOUNDARY + rf"(?:{spec.opening})[ \t]*[:：]?[ \t]*", re.I | re.M),
        re.compile(_BOUNDARY + rf"(?:{spec.cutoff})[ \t]*[:：]?[ \t]*", re.I | re.M),
    )


def _named_rules(code):
    names = _month_names(code)
    if not names:
        return ()
    month = rf"(?P<month>{_alternatives(names)})(?!\w)"
    if code == "en":
        day = r"(?P<day>\d{1,2})(?P<ordinal>st|nd|rd|th)?(?!\w)"
        year = r"(?:(?:,\s*|\s+)(?P<year>\d{4})(?!\d))?"
        return (re.compile(month + r"\.?\s+" + day + year, re.I),
                re.compile(day + r"\s+(?:of\s+)?" + month + year, re.I))
    day = r"(?P<day>\d{1,2})(?:\.|(?:er)\b)?(?!\d)"
    year = r"(?:\s+(?:de\s+)?(?P<year>\d{4})(?!\d))?"
    return (re.compile(day + r"\s+(?:de\s+)?" + month + year, re.I),)


_OPENING_RULES = {code: _opening_rules(code) for code in _LOCALES}
_NAMED_RULES = {code: _named_rules(code) for code in _LOCALES}


def _weekday_rules(code):
    names = _LOCALES[code].weekdays.split()
    result = {word.casefold(): (index, word) for index, word in enumerate(names)}
    if code == "zh":
        for prefix in ("周", "週", "礼拜", "禮拜"):
            result.update({prefix + name[-1]: (index, prefix + name[-1]) for index, name in enumerate(names)})
        for prefix in ("星期", "周", "週", "礼拜", "禮拜"):
            result[prefix + "天"] = (6, prefix + "天")
    if code == "sk":
        result.update({"streda": (2, "streda"), "sobota": (5, "sobota"), "nedeľa": (6, "nedeľa")})
    return result, re.compile(rf"(?:{_alternatives(result)})(?![\w-])" if code != "zh" else _alternatives(result), re.I)


_WEEKDAY_RULES = {code: _weekday_rules(code) for code in _LOCALES}


def _clock_time(match, *, evening=False):
    if match is None:
        return None
    try:
        hour = _number(match["h"])
        period = match["period"]
        minute = _number(match.groupdict().get("m") or match["cn_min"] or "0")
        if (evening or period in ("下午", "晚上")) and 1 <= hour < 12:
            hour += 12
        elif period in ("上午", "早上") and hour == 12:
            hour = 0
        return time(hour, minute)
    except ValueError:
        return None


def _match_clock(tail, code):
    match = _CLOCK.match(tail)
    if not match and code == "zh":
        match = _CJK_CLOCK.match(tail.lstrip(" ，,"))
    # 'at 8:00 pm' must not be interpreted as 08:00.
    if match and re.match(r"\s*(?:a\.?m\.?|p\.?m\.?)\b", match.string[match.end():], re.I):
        value = _clock_time(match)
        if value and 1 <= value.hour <= 12:
            period = re.match(r"\s*([ap])", match.string[match.end():], re.I)[1].lower()
            return time(value.hour % 12 + (12 if period == "p" else 0), value.minute)
    return _clock_time(match)


def _replace_date(match, edits):
    result = match[0]
    locations = sorted((match.start(group) - match.start(), match.end(group) - match.start(), value)
                       for group, value in edits.items() if match.groupdict().get(group))
    for start, end, value in reversed(locations):
        result = result[:start] + value + result[end:]
    return result


def _date_token(text, start, code, reference):
    match = _ISO.match(text, start) or (_CHINESE.match(text, start) if code == "zh" else None)
    if match:
        keys = ("month", "day")
    else:
        match = next((found for pattern in _NAMED_RULES[code] if (found := pattern.match(text, start))), None)
        keys = ("month", "day")
    if not match:
        match = _NUMERIC.match(text, start)
        keys = ("second", "first")
        if match and code in {"en", "zh"} and match["sep"] != ".":
            first, second = int(match["first"]), int(match["second"])
            if first <= 12 and second <= 12 and first != second:
                return match, None, None
            if second > 12:
                keys = ("first", "second")
    if not match:
        return None, None, None
    year_key = "year" if match.groupdict().get("year") else "dot_year"
    try:
        year = _number(match[year_key]) if match.groupdict().get(year_key) else None
        month_text, day_text = (match[key] for key in keys)
        named = _month_names(code).get(month_text.casefold())
        month = named[0] if named else _number(month_text)
        day = _number(day_text)
        value = _calendar_date(year, month, day, reference)
    except ValueError:
        return match, None, None
    months = _LOCALES[code].months.split()
    new_month = months[reference.month - 1] if named else _styled_number(reference.month, month_text)
    if named and code == "en" and len(month_text) <= 4 and month_text.casefold() != months[month - 1].casefold():
        new_month = new_month[:3]
    if named:
        new_month = _case_like(new_month, month_text)
    edits = {keys[0]: new_month, keys[1]: _styled_number(reference.day, day_text)}
    if year is not None:
        edits[year_key] = _styled_number(reference.year, match[year_key], year=True)
    if match.groupdict().get("ordinal"):
        day = reference.day
        edits["ordinal"] = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    replacement = _replace_date(match, edits)
    if code == "fr" and re.search(r"\b\d+er\b", match[0]) and reference.day != 1:
        replacement = re.sub(r"(\d+)er\b", r"\1", replacement)
    return match, value, replacement


def _is_safe_opening_tail(tail, code):
    # If a weekday, time, feast, anniversary or any other clause shares this
    # sentence, don't replace just the date fragment and leave contradictory text.
    if re.match(r"^[ \t]*(?:$|\n|[。！!？?]|\.(?:$|\s))", tail):
        return True
    return code == "zh" and bool(re.match(r"^\s*[，,]\s*(?:亲爱的|让我们|我们一起|愿你|请你|如果你)", tail))


def _findings(text, language, reference):
    # Known locale first, followed by other recognized phrases (mixed scripts).
    priority = [language] if language in _LOCALES else []
    codes = priority + [code for code in _LOCALES if code not in priority]
    found = {}
    for code in codes:
        for kind, pattern in zip(("opening", "cutoff"), _OPENING_RULES[code]):
            for prefix in pattern.finditer(text):
                start = prefix.end()
                if start in found:
                    continue
                match, value, replacement = _date_token(text, start, code, reference)
                if not match and kind == "opening":
                    weekdays, weekday = _WEEKDAY_RULES[code]
                    match = weekday.match(text, start)
                    if match:
                        value = weekdays[match[0].casefold()][0]
                        target_name = _LOCALES[code].weekdays.split()[reference.weekday()]
                        if code == "zh":
                            old_prefix = match[0][:-1]
                            target_name = old_prefix + target_name[-1]
                        replacement = _case_like(target_name, match[0])
                        join = re.match(r"\s*[,，、]\s*|[ \t]+", text[match.end():])
                        if join:
                            second, actual, _ = _date_token(text, match.end() + join.end(), code, reference)
                            if second:
                                found[second.start()] = _Finding(kind, actual, second.start(), second.end())
                if not match and kind == "cutoff" and code == "zh":
                    relative = _RELATIVE_CLOCK_ZH.match(text[start:])
                    if relative:
                        clock = _clock_time(_CJK_CLOCK.fullmatch(relative["clock"]), evening="今晚" in relative[0])
                        if clock:
                            found[start] = _Finding(kind, reference, start, start + relative.end(), clock=clock)
                if match:
                    tail = text[match.end():]
                    if kind == "opening" and not _is_safe_opening_tail(tail, code):
                        replacement = None
                    if kind == "opening" and isinstance(value, date):
                        separator = re.match(r"[ \t,，、]*", tail)
                        weekdays, weekday = _WEEKDAY_RULES[code]
                        trailing = weekday.match(text, match.end() + separator.end())
                        if trailing:
                            replacement = None
                            found[trailing.start()] = _Finding(kind, weekdays[trailing[0].casefold()][0],
                                                                trailing.start(), trailing.end())
                    found[start] = _Finding(kind, value, start, match.end(), replacement,
                                            _match_clock(tail, code) if kind == "cutoff" else None)
    return tuple(found[key] for key in sorted(found))


def _issues(text, findings, reference, cutoff_clock, name):
    result = []
    for item in findings:
        original = text[item.start:item.end]
        if item.value is None:
            message = f"{name}日期「{original}」有歧义或无效，请人工核对。"
            replacement = None
        elif item.kind == "opening":
            expected = reference.weekday() if isinstance(item.value, int) else reference
            if item.value == expected:
                continue
            message = f"{name}开场日期「{original}」与参照日 {reference:%Y-%m-%d} 不符。"
            replacement = item.replacement
        elif item.value < reference or (item.value == reference and cutoff_clock is not None
                and item.clock is not None and item.clock < cutoff_clock):
            display_clock = f"（{item.clock:%H:%M}）" if item.clock is not None else ""
            message = f"{name}截止时间「{original}」{display_clock}早于生成或计划发布时间，请核对。"
            replacement = None
        else:
            continue
        result.append(DateIssue(message, item.start, item.end, original, replacement))
    return result


def _corrected(text, issues):
    for item in sorted(issues, key=lambda issue: issue.start, reverse=True):
        text = text[:item.start] + item.replacement + text[item.end:]
    return text


def review_task_dates(task, language="", *, now=None):
    now = now or datetime.now()
    scheduled_values = _explicit_fields(task, "task_publish_date", _DATE_COLUMNS)
    schedules = {_parse_publish_date(value) for value in scheduled_values}
    verified = len(schedules) == 1 and None not in schedules
    reference = max(now.date(), next(iter(schedules))) if verified else now.date()
    planned_clocks = {_publish_clock(value, reference) for value in scheduled_values} if verified else set()
    cutoff_clock = next(iter(planned_clocks)) if len(planned_clocks) == 1 else None
    if reference == now.date():
        cutoff_clock = max(cutoff_clock or now.time(), now.time())
    primary = str(getattr(task, "task_audio_text", "") or "")
    chinese_values = _explicit_fields(task, "task_audio_text_zh", _ZH_COLUMNS)
    chinese = chinese_values[0] if len(chinese_values) == 1 else ""
    code = normalize_language(language)
    spoken = _findings(primary, code, reference)
    translated = _findings(chinese, "zh", reference) if chinese and chinese != primary else ()
    main_issues = _issues(primary, spoken, reference, cutoff_clock, "配音台词")
    zh_issues = _issues(chinese, translated, reference, cutoff_clock, "中文对照")
    issues = main_issues + zh_issues
    for kind in ("opening", "cutoff"):
        first = {item.value for item in spoken if item.kind == kind and isinstance(item.value, date)}
        second = {item.value for item in translated if item.kind == kind and isinstance(item.value, date)}
        if first and second and first != second:
            issues.append(DateIssue("配音台词和中文对照的日期不一致，请先核对。"))
        if kind == "opening" and (len(first) > 1 or len(second) > 1):
            issues.append(DateIssue("同一份台词有多个不同的开场日期，请先核对。"))
    if issues and scheduled_values and not verified:
        issues.append(DateIssue("计划发布日期无效或有多个不同值，请先核对。"))
    if issues and len(chinese_values) > 1:
        issues.append(DateIssue("任务有多个不同的中文台词列，不能自动改写。"))
    if issues and chinese and chinese != primary and bool(main_issues) != bool(zh_issues):
        issues.append(DateIssue("只有一边的日期能确定要改，未单独修改。"))
    if issues and all(item.replacement for item in issues):
        corrected = _corrected(primary, main_issues)
        return ScriptDateReview(reference, tuple(issues), corrected,
                                _corrected(chinese, zh_issues) if zh_issues else corrected if chinese == primary else None)
    return ScriptDateReview(reference, tuple(issues))


def normalize_language(language):
    return re.split(r"[-_]", str(language or "").strip().casefold(), maxsplit=1)[0] or "unknown"
