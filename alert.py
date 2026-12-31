#!/usr/bin/env python3
"""
Bark 双地点在线预警
地点: 通化东昌区 + 梧州长洲区
推送规格 (2026-11-10 苹果通知适配, 2026-11-16 改为标题 1 行 + 副标题 1 行 + 正文 4 行):
 依据: Bark 官方参数页 (Finb/Bark docs/params.md): subtitle 为可选字段,
 显示在标题下方、正文上方的较小字号位置, 不传则不显示这一行; title 显示在
 通知卡片第一行, body 为通知卡片主要内容。Bark 官方未给逐字段字数上限;
 iOS 锁屏折叠态实际能看全的约标题 40-50 字符、正文 90-120 字符 (第三方实测
 口径, 非 Apple 官方数字), APNs 整条 payload 上限 4096 字节。本文件自设上限
 (留足余量, 中文按字计): 标题 <=18 字, 副标题 <=20 字, 正文每行 <=30 字、
 合计 <=120 字 (最多 4 行), 整条通知合计 <=158 字, 超出用 … 截断。
 - 标题: 最短事件名, 如 温度突变; 紧急只加一个 🚨 前缀, 预警类只加
 一个 ⚠️ 前缀, 其余不加 emoji / 箭头 / 温度
 - 副标题: 时间 + 地点, 如 通化 11-10 09:00
 - 正文: 只留最关键的数据 + 建议, 次要字段 (上次温度、湿度、PM2.5、
 距另一地点距离、来源全称等) 已删掉, 缺数据写 未取到, 不编数
地震分级: 见 _eq_level, 本次改动未放宽任何阈值, 未升任何 timeSensitive 为 critical
天气:
  - 每30分钟: 温度突变>=5°C / 降水概率突变 <30->60%
  - 早上7点:  各地点当天天气
  - 傍晚18点: 各地点今夜到明早
可靠性 (本次新增):
  - http_get_json / bark() 均带重试 (外部请求 3 次, Bark 推送每发 2 次),
    失败只打日志, 不让单个源拖垮整轮
  - 每次成功跑完写 heartbeat.last_ok (UTC), 供 watchdog 模式判断存活
  - watchdog 模式: state 超 15 分钟无成功运行才记一次 stale,
    连续 2 次 stale 且距上次提醒 >1 小时才发一条 timeSensitive 提醒,
    绝不用 critical, 避免单次排队延迟造成误报
状态文件分流 (2026-11-10 晚报刷屏修复):
  - 天气/地震/watchdog 各写各的文件 (wx_state.json / eq_state.json /
    wd_state.json), 不再共用同一个 state.json。之前共用一个文件时,
    两个 workflow 每分钟同时回写, git pull --rebase 必然冲突,
    而回写步骤用 `|| true` 把失败吞掉、表面仍显示成功, 导致
    last_evening=2026-11-10 始终推不回 main, 晚报在 17:00-17:13
    每分钟重发一次 (14 次运行, 28 条)。分流后不同文件 rebase
    不再冲突; 回写失败时 workflow 必须真正报错 (见各 yml)。
  - 首次分流运行时, 各模式从旧 state.json 里只迁移自己那几项
    (见 migrate_legacy_state), 旧文件留作迁移源, 不要删。
"""
import os, sys, json, math, re, time, urllib.request, urllib.parse, datetime

# ---------- 双地点 ----------
LOCATIONS = [
    # 通化寒假暂停 (2026-12-23 用户定, 开学恢复时取消注释即可), 只保留梧州
    # {"name": "通化", "lat": 41.72, "lon": 125.94, "kw": ["通化"], "province": "吉林"},
    {"name": "梧州", "lat": 23.48, "lon": 111.28, "kw": ["梧州"], "province": "广西"},
]
BARK_KEY   = os.environ.get("BARK_KEY", "")
STATE_FILE = os.environ.get(
    "STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"),
)

WMO = {
    0:"晴",1:"大部晴",2:"多云",3:"阴",45:"雾",48:"冻雾",
    51:"毛毛雨",53:"毛毛雨",55:"毛毛雨",56:"冻雨",57:"冻雨",
    61:"小雨",63:"中雨",65:"大雨",66:"冻雨",67:"冻雨",
    71:"小雪",73:"中雪",75:"大雪",77:"雪粒",
    80:"阵雨",81:"阵雨",82:"强阵雨",85:"阵雪",86:"阵雪",
    95:"雷雨",96:"雷雨冰雹",99:"强雷雨冰雹",
}
def wmo(c): return WMO.get(int(c), f"代码{c}")

# ---------- 工具 ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def save_state(s, path=None):
    target = path or STATE_FILE
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, target)

# --- 状态分流: 每个模式只写自己的文件, 互不覆盖 ---
_STATE_KEYS = {
    "weather": {"wx", "last_morning", "last_evening", "nmc_pushed", "heartbeat"},
    "earthquake": {"last_eew_id", "last_eq_id", "last_tsunami_info", "last_usgs", "heartbeat"},
    "watchdog": {"watchdog", "heartbeat"},
}
_MODE_STATE_FILE = {
    "weather": "wx_state.json", "morning": "wx_state.json", "evening": "wx_state.json",
    "earthquake": "eq_state.json", "watchdog": "wd_state.json",
}

def state_file_for(mode, ignore_env=False):
    """该模式的状态文件. 显式设置了 STATE_FILE 环境变量时优先用它
    (workflow 里也会显式传, 双保险); 否则按模式分流; 未知模式用旧 state.json.
    ignore_env=True 时不看环境变量, 直接按模式分流: load_watchdog_state()
    要读天气/地震两个文件的心跳, 在 watchdog workflow 里 STATE_FILE 环境变量
    是 wd_state.json, 不忽略它就会把自己读三遍, 永远看不到对方的心跳
    (2026-11-11 检修发现 wd_state.json 心跳停在 11-10 17:42 的原因)."""
    env = os.environ.get("STATE_FILE")
    if env and not ignore_env:
        return env
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, _MODE_STATE_FILE.get(mode, "state.json"))

def load_state_file(path):
    try:
        with open(path, encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def migrate_legacy_state(legacy, mode):
    """首次分流: 从旧 state.json 里只拿本模式那几项, 别模式的键不带走,
    否则分流后又会把对方的旧值写回自己的文件, 再次互相覆盖."""
    keys = _STATE_KEYS.get(mode, set())
    return {k: v for k, v in (legacy or {}).items() if k in keys}

def load_state_for_mode(mode):
    """加载某模式的状态: 自己的文件在就用它; 不在且旧 state.json 在,
    就从旧文件迁移本模式的键 (下次保存时落盘到自己的文件)."""
    path = state_file_for(mode)
    if os.path.isfile(path):
        return load_state_file(path)
    base = os.path.dirname(os.path.abspath(__file__))
    legacy = os.path.join(base, "state.json")
    if path != legacy and os.path.isfile(legacy):
        print(f"[STATE] {mode}: 自己的 {os.path.basename(path)} 还没有, 从旧 state.json 迁移")
        return migrate_legacy_state(load_state_file(legacy), mode)
    return {}

def freshest_heartbeat(*heartbeats):
    """取最新的一条 heartbeat (按 last_ok 解析, 解析失败的忽略).
    watchdog 要看天气和地震两个模式的存活, 哪个新就信哪个."""
    best, best_dt = {}, None
    for hb in heartbeats:
        if not isinstance(hb, dict):
            continue
        try:
            dt = datetime.datetime.fromisoformat(str(hb.get("last_ok", "")).replace("Z", "+00:00"))
        except Exception:
            continue
        if best_dt is None or dt > best_dt:
            best, best_dt = hb, dt
    return best

def load_watchdog_state():
    """watchdog 自己的状态 (wd_state.json) + 天气/地震两个心跳里最新的一条.
    三个文件各写各的, watchdog 只读天气/地震的心跳, 不写它们的文件."""
    s = load_state_for_mode("watchdog")
    candidates = [s.get("heartbeat")]
    for mode in ("weather", "earthquake"):
        # 必须 ignore_env: watchdog workflow 里 STATE_FILE 环境变量是
        # wd_state.json, 不忽略就会把自己读三遍 (2026-11-11 检修根因)
        p = state_file_for(mode, ignore_env=True)
        if os.path.isfile(p):
            candidates.append(load_state_file(p).get("heartbeat"))
    s["heartbeat"] = freshest_heartbeat(*candidates)
    return s

def http_get_json(url, timeout=12, retries=3, headers=None):
    """外部请求带重试: 3 次, 间隔 2s / 5s, 3 次都失败才抛, 调用方按源分别捕获."""
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers=headers or {"User-Agent": "bark-alert/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last_exc = e
            print(f"[HTTP] attempt {attempt}/{retries} failed {url[:80]}: {e}")
            if attempt < retries:
                time.sleep(2 if attempt == 1 else 5)
    raise last_exc

# 自设上限: 标题<=18字, 副标题<=20字, 正文每行<=20字(一句一行, 不折行)、合计<=80字
TITLE_MAX, SUBTITLE_MAX, BODY_LINE_MAX, BODY_MAX = 18, 20, 20, 83

# 通知图标: Bark 官方 icon 字段 = 图片 URL, 替换通知里默认的 Bark 图标,
# 图标缓存在手机上, 同一 URL 只下载一次, 首次下载超 10 秒退回默认图标,
# 需要 iOS 15 及以上 (Finb/Bark docs/params.md)。官方没给格式/尺寸要求,
# 也没有现成的分类型图标, 所以图标文件放本仓库 icons/ 目录, 用
# raw.githubusercontent.com 直链; 文件随代码一起推上去后链接才生效,
# 推上去之前图标 URL 是 404, 那条推送会显示默认 Bark 图标, 不会失败。
ICON_BASE = "https://raw.githubusercontent.com/qq2641205717-tech/bark-alert/main/icons"
ICONS = {
    "temp_up": "temp_up.png", "temp_down": "temp_down.png",
    "rain_start": "rain_start.png", "rain_stop": "rain_stop_v2.png",
    "rain_heavy": "rain_heavy.png", "snow": "snow.png",
    "sunny": "sunny_v2.png", "air_bad": "air_bad.png",
    "morning": "morning_v2.png", "evening": "evening_v2.png",
    "earthquake": "earthquake.png", "tsunami": "tsunami.png",
    "warning": "warning.png", "system": "system.png",
    # 中央气象台预警种类图标 (2026-11-16, 每种预警一个, 180x180 PNG)
    "typhoon": "typhoon.png", "rainstorm": "rainstorm.png",
    "blizzard": "blizzard.png", "cold_wave": "cold_wave.png",
    "strong_wind": "strong_wind.png", "sandstorm": "sandstorm.png",
    "high_temp": "high_temp.png", "drought": "drought.png",
    "thunder": "thunder.png", "hail": "hail.png",
    "frost": "frost.png", "fog": "fog.png",
    "haze": "haze.png", "road_ice": "road_ice.png",
    "road_snow": "road_snow_v2.png", "storm_wind": "storm_wind.png",
    "sea_gale": "sea_gale.png", "forest_fire": "forest_fire.png",
    "low_temp": "low_temp.png", "freezing": "freezing.png",
}

# 预警种类 -> 图标 key, 未列出的新种类兜底用通用 warning 图标
NMC_ICON = {
    "台风": "typhoon", "暴雨": "rainstorm", "暴雪": "blizzard",
    "寒潮": "cold_wave", "大风": "strong_wind", "沙尘暴": "sandstorm",
    "高温": "high_temp", "干旱": "drought", "雷电": "thunder",
    "冰雹": "hail", "霜冻": "frost", "大雾": "fog",
    "霾": "haze", "道路结冰": "road_ice", "道路冰雪": "road_snow",
    "雷雨大风": "storm_wind", "海上大风": "sea_gale",
    "森林火险": "forest_fire", "低温": "low_temp", "冰冻": "freezing",
}

def _clip(text, n):
    """超长截断, 保留前 n-1 字 + …, 保证苹果通知上能看完."""
    t = "" if text is None else str(text)
    return t if len(t) <= n else t[:n - 1] + "…"

def _disp_width(t):
    """显示宽度: 中文/全角算2, ASCII算1。一行能放20个汉字=宽度40。"""
    return sum(2 if ord(c) > 0x2E7F else 1 for c in str(t))

def _clip_line(text, width=40):
    """正文一行截断按显示宽度算, 不按字符数: 含数字英文的数据行
    (如「降水10%, AQI 160, PM2.5 20」25字符但只占半行宽)不会被误截。"""
    t = "" if text is None else str(text)
    if _disp_width(t) <= width:
        return t
    out, w = "", 0
    for c in t:
        cw = 2 if ord(c) > 0x2E7F else 1
        if w + cw > width - 2:  # 给 … 留宽度
            break
        out += c; w += cw
    return out + "…"

def bark(title, subtitle, l1, l2=None, l3=None, l4=None, level="timeSensitive", sound=None, group="wx", url=None, icon=None):
    """苹果通知: title 标题 1 行 / subtitle 副标题 1 行 / body 正文最多 4 行.
    subtitle 为 Bark 官方可选字段, 不传则 iOS 不显示这一行, 本文件总是传.
    icon 为 ICONS 里的 key (如 "temp_up"), 按提醒类型选图标, 传错 key 则不发 icon.
    正文只写有用的内容, 不写「来源: 中央气象台」这类无关紧要的凑数行."""
    if not BARK_KEY:
        print("[WARN] BARK_KEY 未设置"); return False
    if level == "critical":
        times = 3
    else:
        times = 1
    title = _clip(title, TITLE_MAX)
    subtitle = _clip(subtitle, SUBTITLE_MAX)
    lines = [_clip_line(x, BODY_LINE_MAX * 2) for x in (l1, l2, l3, l4) if x]
    body = "\n".join(lines)
    payload = {"title": title, "subtitle": subtitle, "body": body,
               "level": level, "group": group}
    if sound: payload["sound"] = sound
    if url:   payload["url"] = url
    if icon and icon in ICONS:
        payload["icon"] = ICON_BASE + "/" + ICONS[icon]
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # 2026-11-18 早报漏推教训: 以前 bark() 不返回值, 调用方无从知道
    # 推没推成; send_morning_if_due 不管成败都把 last_morning 标成已发,
    # 导致状态文件写着已发、用户手机上却一条都没有, 且当天再也不会重试。
    # 现在返回 True/False, 早晚报只在全部地点都推成功时才标记已发。
    all_sent = True
    for n in range(times):
        sent = False
        for attempt in range(1, 3):
            try:
                req = urllib.request.Request(
                    f"https://api.day.app/{BARK_KEY}", data=data,
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=12) as r:
                    print(f"[BARK] {title} ({n+1}/{times}) -> {json.loads(r.read())}")
                sent = True
                break
            except Exception as e:
                print(f"[BARK ERROR] {title} ({n+1}/{times}) attempt {attempt}: {e}")
                if attempt < 2:
                    time.sleep(2)
        if not sent:
            print(f"[BARK FAIL] {title} ({n+1}/{times}) 2 次都未发出, 丢弃不补发")
            all_sent = False
    return all_sent

def fmt_time(t):
    """把 '2026-11-10 02:15:00' / ISO 时间统一成 '11-10 02:15', 解析失败原样返回."""
    s = str(t or "").strip()
    if len(s) >= 16 and s[4:5] == "-" and s[7:8] == "-":
        return s[5:16].replace("T", " ")
    return s

def fmt_bj_now():
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)

def fmt_bj_now_str():
    """当前北京时间, 统一为 '11-10 09:00'."""
    return fmt_bj_now().strftime("%m-%d %H:%M")

def fmt_iso_bj(s):
    """ISO UTC 时间 (如 '2026-11-10T03:45:26Z') 转北京时间 '11-10 11:45', 解析失败为 '未取到'."""
    try:
        dt = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return (dt + datetime.timedelta(hours=8)).strftime("%m-%d %H:%M")
    except Exception:
        return "未取到"

def fmt_title(loc, event, prefix=""):
    """统一标题: 【地点】事件名, prefix 只允许 '' / '🚨' / '⚠️' 其中一个."""
    return f"{prefix}【{loc}】{event}" if prefix else f"【{loc}】{event}"

def _txt(x):
    """文本字段: 空 / '?' / None 一律写 '未取到', 不编数."""
    s = "" if x is None else str(x).strip()
    return s if s and s != "?" else "未取到"

def _temp(x):
    """温度字段: 数值写 'X°C', 拿不到写 '未取到'."""
    if x is None or str(x).strip() in ("", "?"):
        return "未取到"
    return f"{x}°C"

def _km(x):
    """距离字段: 数值写 'Xkm', 拿不到写 '未取到'."""
    try:
        return f"{float(x):.0f}km"
    except Exception:
        return "未取到"

def _deg(x):
    """温度简写: 数值取整写 '5°', 拿不到写 '未取到' (省字数)."""
    try:
        return f"{float(x):.0f}°"
    except Exception:
        return "未取到"

def _sub(loc, time_str):
    """副标题统一格式: 只写时间 'MM-DD HH:MM', 不重复地点 (地点已在标题里)."""
    return fmt_time(time_str)

def _aqi_advice(tag):
    if tag == "fresh":
        return "适宜户外活动"
    if tag in ("polluted", "severe"):
        return "请减少户外活动"
    return "请注意防护"

def eq_short(nearest_name, time_str, dist, depth, intensity, source, epi_full=None):
    """地震文案 (副标题 + 正文 3 行):
    subtitle 'MM-DD HH:MM' / L1 '震中: <震中地名全称>' / L2 '距最近点: …; 深度: …; 烈度: …'
    / L3 '来源: …'。2026-11-29 徐闻地震教训: 以前正文不写震中全称、
    标题只写最近监控点 (梧州), 用户收到也认不出是哪里的地震。"""
    depth_txt = _km(depth)
    intensity_txt = str(intensity).strip() if str(intensity).strip() not in ("", "?") else "未取到"
    return (
        _sub(nearest_name, time_str),
        f"震中: {_txt(epi_full)}",
        f"距{nearest_name}: {_km(dist)}, 深度: {depth_txt}",
        f"烈度: {intensity_txt}, 来源: {_txt(source)}",
    )

_EQ_DIVISIONS = ("自治区", "直辖市", "自治州", "地区", "省", "市", "盟", "州")

def _eq_place(raw):
    """震中地名简称: 去掉省/市/地区等上级行政区划, 只留县及以下
    ('广东湛江市徐闻县海域' -> '徐闻县海域'; '新疆和田地区皮山县' -> '皮山县')。
    英文地名去 'NN km DIR of ' 前缀再取逗号前一段
    ('52 km NE of Haikou, China' -> 'Haikou')。拿不到写 '未取到'。"""
    s = _txt(raw)
    if s == "未取到":
        return s
    m = re.match(r"^\d+\s*km\s+\w+\s+of\s+", s)
    if m:
        s = s[m.end():]
        if ", " in s:
            s = s.split(", ", 1)[0]
        return s.strip() or "未取到"
    while True:
        cut = None
        for suf in _EQ_DIVISIONS:
            i = s.find(suf)
            if 0 <= i < len(s) - len(suf):
                cut = i + len(suf)
                break
        if cut is None:
            break
        s = s[cut:]
    return s or "未取到"

def _eq_title(place, tag, mag, level):
    """地震标题: 【震中简称】标签 M震级, 标题总长卡在 TITLE_MAX 内,
    宁可截短地名也不截事件部分。"""
    event = f"{tag} M{mag}"
    prefix = "🚨" if level == "critical" else ""
    budget = TITLE_MAX - len(prefix) - 2 - len(event)
    p = place if len(place) <= budget else place[:max(budget, 0)]
    return fmt_title(p, event, prefix=prefix)

def other_loc(nearest_name):
    """返回另一个监控点的名字和到它的距离计算用地点, 供 eq_short 用."""
    for loc in LOCATIONS:
        if loc["name"] != nearest_name:
            return loc
    return LOCATIONS[0]

def aqi_text(aqi, pm25):
    """AQI/PM2.5 一段, 统一为 'AQI 70, PM2.5 20', 拿不到写 '未取到', 不编数."""
    if aqi is None:
        return "未取到"
    return f"AQI {aqi}, PM2.5 {pm25}"

def hav(la1, lo1, la2, lo2):
    R=6371.0
    p1,p2=math.radians(la1),math.radians(la2)
    dp=math.radians(la2-la1); dl=math.radians(lo2-lo1)
    a=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return R*2*math.asin(math.sqrt(a))

def nearest_loc(elat, elon):
    best = None
    for loc in LOCATIONS:
        d = hav(loc["lat"], loc["lon"], elat, elon)
        if best is None or d < best[1]:
            best = (loc["name"], d)
    return best

# ---------- 天气 ----------
def fetch_wx(loc):
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={loc['lat']}&longitude={loc['lon']}"
           "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
           "&hourly=temperature_2m,precipitation_probability,weather_code"
           "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
           "&timezone=Asia%2FShanghai&forecast_days=3")
    return http_get_json(url)

def fetch_aqi(loc):
    url = (f"https://air-quality-api.open-meteo.com/v1/air-quality?latitude={loc['lat']}&longitude={loc['lon']}"
           "&current=us_aqi,pm2_5,pm10&timezone=Asia%2FShanghai")
    return http_get_json(url)

def aqi_level(aqi):
    if aqi <= 50:  return "🌿", "空气很清新", "fresh"
    if aqi <= 100: return "🙂", "空气一般", None
    if aqi <= 150: return "😷", "轻度污染", None
    if aqi <= 200: return "😷", "空气被污染", "polluted"
    return "🚨", "空气严重污染", "severe"

def send_morning_if_due(s, persist=None):
    """早报: 7-10 点窗口内、今天还没发过才发, 推成功才把标记写下来.
    推失败不标记, 下一分钟 (仍在窗口内) 再试 (2026-11-18 早报漏推教训:
    以前不管成败都标记, 状态写着已发、手机上却没有, 当天再也不会补发)."""
    bj_now = fmt_bj_now()
    bj_date = bj_now.strftime("%Y-%m-%d")
    if 7 <= bj_now.hour < 10 and s.get("last_morning") != bj_date:
        print(f"[FORECAST] 发送早报 {bj_now.strftime('%H:%M')}")
        if morning_forecast():
            s["last_morning"] = bj_date
            if persist:
                persist(s)
            return True
        # 推失败不标记: 下一分钟 (仍在 7-10 点窗口内) 会再试, 不会整天漏掉
        print("[FORECAST] 早报推送失败, 未标记已发, 下一分钟重试")
        return False
    return False

def send_evening_if_due(s, persist=None):
    """晚报: 17-22 点窗口内、今天还没发过才发, 发完立刻落盘 (同上).
    这就是 2026-11-10 刷屏的直接防线: 标记一旦落盘, 下一分钟
    读到的就是今天已发, 不会再推."""
    bj_now = fmt_bj_now()
    bj_date = bj_now.strftime("%Y-%m-%d")
    if 17 <= bj_now.hour < 22 and s.get("last_evening") != bj_date:
        print(f"[FORECAST] 发送晚报 {bj_now.strftime('%H:%M')}")
        if evening_forecast():
            s["last_evening"] = bj_date
            if persist:
                persist(s)
            return True
        print("[FORECAST] 晚报推送失败, 未标记已发, 下一分钟重试")
        return False
    return False

def check_weather(s, persist=None):
    wx = s.setdefault("wx", {})
    # 清理已从监控列表移除的旧地点残留状态(如已删除的海参崴)
    valid_names = {loc["name"] for loc in LOCATIONS}
    for k in list(wx.keys()):
        if k not in valid_names:
            wx.pop(k, None)
    # --- 早晚报: 按北京时间窗口判断, 每天只发一次 ---
    send_morning_if_due(s, persist=persist)
    send_evening_if_due(s, persist=persist)
    for loc in LOCATIONS:
        name = loc["name"]
        temp = None; wind = "?"; code = 0; apparent = "?"; humidity = "?"
        # AQI 先取一次, 供本轮天气文案复用 (取不到为 None, 文案里不编数);
        # 去重逻辑仍在后面的 AQI 段, 只用这里取到的值, 不重复请求
        cur_aqi, cur_pm25 = None, None
        st = wx.setdefault(name, {"last_temp":None, "last_rain_prob":0, "last_aqi":None})
        try:
            _aq = fetch_aqi(loc)
            cur_aqi = int(_aq["current"]["us_aqi"])
            cur_pm25 = _aq["current"].get("pm2_5", "?")
        except Exception as e:
            print(f"[AQI {name} PREFETCH ERR] {e}")
        try:
            d = fetch_wx(loc); cur = d["current"]
            temp = cur["temperature_2m"]; code = int(cur.get("weather_code",0))
            wind = cur.get("wind_speed_10m","?")
            apparent = cur.get("apparent_temperature", "?")
            humidity = cur.get("relative_humidity_2m", "?")
            lt = st.get("last_temp")
            now_txt = fmt_time(cur.get("time", "")) or fmt_bj_now_str()
            if lt is not None and abs(temp-lt) >= 5:
                diff = temp-lt; arrow = "升温" if diff>0 else "降温"
                bark(fmt_title(name, "温度突变"), _sub(name, now_txt),
                    f"现在{_deg(temp)}, 体感{_deg(apparent)}",
                        f"{arrow}{abs(diff):.1f}°, 注意增减衣物",
                            f"风{wind}km/h, AQI{cur_aqi if cur_aqi is not None else '未取到'}",
                            icon="temp_up" if diff > 0 else "temp_down", level="timeSensitive", group="wx")
            h = d["hourly"]; times=h["time"]; probs=h["precipitation_probability"]
            now = cur["time"]; idx = next((i for i,t in enumerate(times) if t>=now), 0)
            nxt = max((int(probs[j] or 0) for j in range(idx, min(idx+4, len(probs)))), default=0)
            _t3 = [float(x) for x in h.get("temperature_2m", [])[idx:idx+4]]
            t3_txt = f"{min(_t3):.0f}~{max(_t3):.0f}°C" if _t3 else "未取到"
            st["last_temp"] = temp; st["last_rain_prob"] = nxt

            # --- 雨/雪变化检测(基于降水概率状态机, 防抖动) ---
            # 状态: 1=在下雨/雪, 0=不在, None=模糊带(30-50%不触发变化)
            def rain_state(p):
                return 1 if p >= 50 else (0 if p < 30 else None)
            def precip_type(c):
                if c in (51,53,55,56,57,61,63,65,66,67,80,81,82,95,96,99): return "雨"
                if c in (71,73,75,77,85,86): return "雪"
                return ""
            now_ts = time.time()
            st.setdefault("last_rain_state", None)
            st.setdefault("last_rain_change", 0)
            st.setdefault("last_nxt", 0)
            old_st = st.get("last_rain_state")
            new_st = rain_state(nxt)
            pt = precip_type(code)
            cooldown = 2 * 3600  # 同一地点同类提醒冷却2小时
            # 首采只建基线, 不推
            if old_st is None:
                if new_st is not None:
                    st["last_rain_state"] = new_st
                    st["last_nxt"] = nxt
            # 开始下雨/雪
            elif new_st == 1 and old_st == 0 and (now_ts - st.get("last_rain_change",0)) >= cooldown:
                bark(fmt_title(name, f"{pt or '降雨'}开始"), _sub(name, now_txt),
                    f"未来3小时降水{nxt}%",
                        f"{'注意防滑' if pt == '雪' else '出门请带伞'}",
                            icon="snow" if pt == "雪" else "rain_start", level="timeSensitive", sound="rain", group="wx")
                st["last_rain_state"] = 1; st["last_rain_change"] = now_ts
            # 雨/雪停了
            elif new_st == 0 and old_st == 1 and (now_ts - st.get("last_rain_change",0)) >= cooldown:
                bark(fmt_title(name, f"{pt or '降雨'}趋停"), _sub(name, now_txt),
                    f"未来3小时降水{nxt}%",
                        "可择机出行",
                            icon="rain_stop", level="timeSensitive", group="wx")
                st["last_rain_state"] = 0; st["last_rain_change"] = now_ts
            # 雨越下越大: 降水概率比上次涨>=30且已在下雨
            elif new_st == 1 and old_st == 1 and nxt - st.get("last_nxt",0) >= 30 and (now_ts - st.get("last_rain_change",0)) >= cooldown:
                bark(fmt_title(name, f"{pt or '降雨'}越下越大"), _sub(name, now_txt),
                    f"未来3小时降水{nxt}%",
                        "注意防范强降水",
                            icon="rain_heavy", level="timeSensitive", sound="rain", group="wx")
                st["last_rain_change"] = now_ts
            if new_st is not None:
                st["last_rain_state"] = new_st
                st["last_nxt"] = nxt
            print(f"[WX] {name} {temp}° {wmo(code)} 近3h降水{nxt}%")
        except Exception as e:
            print(f"[WX {name} ERR] {e}")

        # AQI 变化检测 (复用本轮开头已取到的 AQI, 不再重复请求;
        # 阈值/去重逻辑不变: 只有 tag 跨档才推)
        try:
            if cur_aqi is None:
                raise ValueError("AQI prefetch failed")
            aqi = cur_aqi
            pm25 = cur_pm25
            st2 = wx.get(name, st)
            la = st2.get("last_aqi")
            emoji, desc, tag = aqi_level(aqi)
            print(f"[AQI] {name} AQI={aqi} (上次{la})")
            if la is not None:
                _, _, old_tag = aqi_level(la)
                if tag and tag != old_tag:
                    _wx_txt = (f"{wmo(code)}"
                               if 'temp' in locals() and temp is not None else "未取到")
                    bark(fmt_title(name, "空气质量变化"), _sub(name, fmt_bj_now_str()),
                        f"AQI{aqi}, PM2.5 {pm25}",
                            _aqi_advice(tag),
                                icon="air_bad", level="timeSensitive", group="wx")
                    print(f"[AQI] {name} {la}->{aqi} {tag}")
            st2["last_aqi"] = aqi
        except Exception as e:
            print(f"[AQI {name} ERR] {e}")

def morning_forecast():
    """返回 True 当且仅当全部地点都推成功; 任一地点取数失败或 Bark
    推送失败都返回 False, 调用方不标记已发、下一分钟重试。"""
    ok_all = True
    sent_any = False
    for loc in LOCATIONS:
        name = loc["name"]
        try:
            d = fetch_wx(loc); daily = d["daily"]; cur = d["current"]
            today_code = daily["weather_code"][0]
            tmax = daily["temperature_2m_max"][0]
            tmin = daily["temperature_2m_min"][0]
            pmax = daily["precipitation_probability_max"][0]
            wind = cur.get("wind_speed_10m","?")
            apparent = cur.get("apparent_temperature", "?")
            humidity = cur.get("relative_humidity_2m", "?")
            # AQI 只做文案补充, 取不到不编数, 失败不影响早报
            try:
                _aq = fetch_aqi(loc)
                _aqi = int(_aq["current"]["us_aqi"]); _pm25 = _aq["current"].get("pm2_5", "?")
                _aqi_txt = f"AQI {_aqi}, PM2.5 {_pm25}"
            except Exception:
                _aqi_txt = "未取到"
            if bark(fmt_title(name, "今日天气"), f"{fmt_bj_now_str()}发布",
                f"{wmo(today_code)}, 最高{_deg(tmax)}, 最低{_deg(tmin)}",
                    f"降水{pmax}%, {_aqi_txt}",
                        icon="sunny" if today_code in (0, 1) else "morning", level="timeSensitive", group="wx"):
                sent_any = True
            else:
                print(f"[MORNING {name} BARK FAIL]")
                ok_all = False
        except Exception as e:
            print(f"[MORNING {name} ERR] {e}")
            ok_all = False
    return ok_all and sent_any

def evening_forecast():
    """返回 True 当且仅当全部地点都推成功; 失败不标记已发、下一分钟重试
    (同 morning_forecast, 2026-11-18 早报漏推的教训)。"""
    ok_all = True
    sent_any = False
    for loc in LOCATIONS:
        name = loc["name"]
        try:
            d = fetch_wx(loc)
            h = d["hourly"]; times=h["time"]; temps=h["temperature_2m"]
            probs=h["precipitation_probability"]; codes=h["weather_code"]
            now = d["current"]["time"]; idx = next((i for i,t in enumerate(times) if t>=now), 0)
            seg = temps[idx:idx+15]
            night_low = min(seg) if seg else d["current"]["temperature_2m"]
            morning_idx = next((i for i in range(idx, len(times))
                                if times[i][11:13] in ("06","07") and i < idx+15), idx+12)
            morn_temp = temps[morning_idx] if morning_idx < len(temps) else temps[-1]
            night_code = codes[idx+6] if idx+6 < len(codes) else codes[idx]
            max_rain = max((int(probs[j] or 0) for j in range(idx, min(idx+15,len(probs)))), default=0)
            morn_code = codes[morning_idx] if morning_idx < len(codes) else night_code
            wind = d["current"].get("wind_speed_10m", "?")
            try:
                _aq = fetch_aqi(loc)
                _aqi = int(_aq["current"]["us_aqi"]); _pm25 = _aq["current"].get("pm2_5", "?")
                _aqi_txt = f"AQI {_aqi}, PM2.5 {_pm25}"
            except Exception:
                _aqi_txt = "未取到"
            if bark(fmt_title(name, "今夜到明早"), f"{fmt_bj_now_str()}发布",
                f"夜间{wmo(night_code)}, 最低{night_low:.0f}°",
                    f"明早{wmo(morn_code)}{morn_temp:.0f}°, 降水{max_rain}%",
                        icon="evening", level="timeSensitive", group="wx"):
                sent_any = True
            else:
                print(f"[EVENING {name} BARK FAIL]")
                ok_all = False
        except Exception as e:
            print(f"[EVENING {name} ERR] {e}")
            ok_all = False
    return ok_all and sent_any

# ---------- 中央气象台官方预警 ----------
def precise_place(station):
    """标题里的精确发布地: 省级写省, 市写市名, 区/县/县级市写 市+区/县名.
    如 吉林省 / 通化 / 通化东昌区 / 通化柳河县 / 通化梅河口 / 广西 / 梧州长洲区."""
    s = station.replace("气象台", "")
    parts = re.findall(r".+?(?:省|自治区|自治州|市|区|县)", s)
    if not parts:
        return s
    if len(parts) == 1:
        p = parts[0]
        if p == "广西壮族自治区":
            return "广西"
        # 市级站写市名不带「市」(通化市气象台 -> 通化), 省级保留全称
        return p[:-1] if p.endswith("市") and len(p) > 2 else p
    rest = parts[1:]
    city = rest[0][:-1] if rest[0].endswith("市") else rest[0]
    if len(rest) == 1:
        return city
    tail = "".join(rest[1:])
    if tail.endswith("市"):
        tail = tail[:-1]
    return city + tail

def _station_short(station):
    """站点短名, 供正文列举涉及地点用, 如 梅河口/柳河/通化县/东昌区/吉林省。
    通化县/通化市保留后缀以区分, 其他区/县/县级市去后缀, 省去一行字数防折行。
    去后缀后只剩 1 个字时保留后缀 (如 藤县不写成 藤, 单字一行像缺字)。"""
    s = station.replace("气象台", "")
    parts = re.findall(r".+?(?:省|自治区|自治州|市|区|县)", s)
    if not parts:
        return s
    last = parts[-1]
    if last in ("通化县", "通化市"):
        return last
    if last.endswith("市") or last.endswith("县"):
        short = last[:-1]
        return short if len(short) >= 2 else last
    return last

def _stations_line(stations, matched=None):
    """正文第 1 行: 只写标题里没有的信息。
    多站时列举涉及地点短名; 单站是省级预警时写覆盖哪座城市
    (如吉林省预警为何推给通化); 单站本地预警标题已有精确地点,
    正文不再重复一遍, 返回 None 让这一行消失。
    iOS 通知正文一行实际约 20 字, 超出会折行, 所以只留一行能放下的, 超出加 等。"""
    if len(stations) == 1:
        st = stations[0]
        if ("省气象台" in st or "自治区气象台" in st) and matched:
            return f"覆盖{matched}"
        return None
    names = [_station_short(st) for st in stations]
    LIMIT = 19
    cur, keep = 0, []
    for nm in names:
        add = len(nm) + (1 if keep else 0)
        if cur + add > LIMIT:
            break
        keep.append(nm)
        cur += add
    line = "、".join(keep)
    if len(keep) < len(names):
        line += "等"
    return line

_DETAIL_CACHE = {}

def _fetch_alarm_blocks(url):
    """拉一条预警的详情页, 返回 alarmtext 各块的纯文本列表 (已去标签),
    拉不到返回 []。同一次运行内按 URL 缓存, 省级匹配和正文提取共用一次请求。
    只看 alarmtext 正文块, 不含导航链接, 避免「进入XX天气预报」误命中。"""
    if not url:
        return []
    full = url if url.startswith("http") else "http://www.nmc.cn" + url
    if full in _DETAIL_CACHE:
        return _DETAIL_CACHE[full]
    blocks = []
    try:
        req = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            html = r.read().decode("utf-8", "ignore")
        raw = re.findall(r"<div id=alarmtext>(.*?)</div>", html, re.S)
        blocks = [" ".join(re.sub(r"<[^>]+>", " ", b).split()) for b in raw]
        blocks = [b for b in blocks if b]
    except Exception as e:
        print(f"[NMC DETAIL ERR] {e}")
    _DETAIL_CACHE[full] = blocks
    return blocks

# 预警描述只写一句: 影响 + 你该做什么, 合并成一行写满(18-20字), 不分两行也不写太少。
# 不再摘官方防御指南原文: 里面大半是写给政府、机场、高速公路等单位的
# (如「加强调度指挥」), 不是用户该做的事。
NMC_DESC = {
    "道路冰雪": "路面结冰积雪很滑，出行减速防滑防摔倒",
    "道路结冰": "路面结冰容易打滑，走路骑车小心防滑慢行",
    "霾": "空气质量差能见度低，戴口罩减少户外活动",
    "大雾": "能见度低看不清路，出行慢行开车开雾灯",
    "暴雪": "降雪量大路面很滑，尽量少出门注意保暖",
    "大雪": "降雪明显路面湿滑，出行防滑注意添衣保暖",
    "暴雨": "雨势很大容易积水，避开低洼路段和河边",
    "寒潮": "气温将大幅下降，添衣保暖关好门窗防感冒",
    "大风": "阵风明显风力大，远离广告牌大树和高空坠物",
    "雷电": "雷电活动频繁，别在户外和树下停留避雨",
    "冰雹": "可能出现冰雹天气，尽量进室内护好头和车",
    "高温": "气温很高容易中暑，多喝水避开正午暴晒",
    "台风": "台风风雨较强，关好门窗尽量留在室内别出门",
    "沙尘暴": "沙尘大能见度低，戴口罩护目镜减少外出",
    "干旱": "降水偏少旱情持续，注意节约用水别浪费",
    "霜冻": "可能出现霜冻天气，早晚添衣保暖注意防滑",
    "低温": "气温偏低天气寒冷，添衣保暖关好门窗防感冒",
    "冰冻": "可能冻雨路面湿滑，出行减速防滑防摔倒",
    "冻雨": "可能冻雨路面湿滑，出行减速防滑防摔倒",
    "雷雨大风": "雷雨伴大风，避免户外活动远离大树广告牌",
    "强对流": "短时强风雨伴冰雹，尽量留室内关好门窗",
    "海上大风": "海上风力较大阵风强，避免海上活动远离海边",
    "森林火险": "森林火险等级高，不在野外用火别乱扔烟头",
    "地质灾害": "可能发生滑坡泥石流，远离山坡河沟和陡坡",
    "山洪": "可能暴发山洪灾害，远离河道低洼处别涉水",
    "洪水": "河流水位上涨，远离河道低洼处不要涉水",
    "雪灾": "积雪严重交通受阻，尽量少出门注意保暖",
}
def match_provincial_alert(a):
    """省级预警(如「吉林省气象台发布霾黄色预警」)标题里没有具体地名,
    只看标题会漏掉覆盖本市的预警。拉详情页, 只看正文 alarmtext
    那几块(不含导航链接, 避免「进入XX天气预报」误命中), 提到
    通化/梧州才算命中。详情页拉不到就返回 None, 不硬匹配。"""
    blocks = _fetch_alarm_blocks(a.get("url", ""))
    text = " ".join(blocks)
    for loc in LOCATIONS:
        if any(k in text for k in loc["kw"]):
            return loc["name"]
    return None

def check_nmc_alerts(s, persist=None):
    """去重逻辑:
    - 首次运行只建基线不轰炸
    - 同key的issuetime变了(气象台新发布/更新) -> 重推
    - 持续预警每3小时再推一次提醒(防止用户遗忘)
    - 预警不在当次 API 列表里时保留记录, 防止 API 分页/波动导致重推;
      解除后重发的预警靠 issuetime 变化识别
    - 推完立刻落盘 (persist), 即使后面进程提前退出, 已发标记也不会丢
    """
    try:
        # 按省份拉, 不拉全国: 全国活跃预警高峰有1485条, pageSize=1000只拿到
        # 最近约8小时的, 老预警掉出第一页后3小时持续提醒就断了(2026-12-31实测)。
        # 按省份拉广西只有35条, 全部在生效的都拿得到。走带重试的 http_get_json。
        alerts, _seen = [], set()
        for prov in sorted({loc.get("province", "") for loc in LOCATIONS}):
            d = http_get_json(
                "http://www.nmc.cn/rest/findAlarm?pageNo=1&pageSize=1000"
                f"&signaltype=&signallevel=&province={urllib.parse.quote(prov)}",
                headers={"User-Agent": "Mozilla/5.0"})
            for a in d.get("data",{}).get("page",{}).get("list",[]):
                k = (a.get("title",""), a.get("issuetime",""))
                if k not in _seen:
                    _seen.add(k); alerts.append(a)
        print(f"[NMC] {'/'.join(loc['name'] for loc in LOCATIONS)}所在省预警{len(alerts)}条")

        current = {}
        for a in alerts:
            title = a.get("title","")
            matched = next((loc["name"] for loc in LOCATIONS if any(k in title for k in loc["kw"])), None)
            if not matched and ("省气象台" in title or "自治区气象台" in title):
                # 省级预警标题里没有地名 (如「吉林省气象台发布霾黄色预警」),
                # 但正文可能覆盖本市, 拉详情页核对, 别漏报
                matched = match_provincial_alert(a)
            if not matched: continue
            # 标题格式固定为「XX气象台发布YY蓝色预警信号」，种类直接从标题提，
            # 不再维护关键词白名单（新种类如“道路冰雪”不用再手动加）。
            m = re.search(r"(?:发布|解除)(.+?)(红|橙|黄|蓝)色预警", title)
            wtype = m.group(1) if m else "天气"
            color = m.group(2) if m else "蓝"
            key = f"{matched}|{wtype}|{color}"
            station = title.split("发布")[0]
            current.setdefault(key, {"stations":[], "time":a.get("issuetime",""), "url":a.get("url","")})["stations"].append(station)

        pushed = s.get("nmc_pushed", {})
        first_run = not pushed
        now = datetime.datetime.now().timestamp()
        REMIND_INTERVAL = 3 * 3600  # 持续预警3小时提醒一次

        for key, info in current.items():
            prev = pushed.get(key, {})
            # 兼容旧格式 (值为True)
            if not isinstance(prev, dict):
                prev = {}
            need_push = False
            sent_ok = True
            reason = ""

            if first_run:
                # 首次运行: 如果预警是最近12小时内发的, 也推一次(不漏报新预警)
                try:
                    t = info["time"].replace("/", "-")
                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                        try:
                            itime = datetime.datetime.strptime(t[:19], fmt)
                            break
                        except:
                            continue
                    age_hours = (datetime.datetime.now() - itime).total_seconds() / 3600
                    if age_hours < 12:
                        need_push = True
                        reason = "当前活跃预警"
                except:
                    pass
            elif prev.get("issuetime") != info["time"]:
                need_push = True
                reason = "新发布/更新"
            elif now - prev.get("last_push", 0) > REMIND_INTERVAL:
                need_push = True
                reason = "持续提醒"

            if need_push:
                matched, wtype, color = key.split("|")
                # 天气预警全部只通知, 不响铃 (级别不变)
                level = "timeSensitive"
                sound = None
                ns = len(info["stations"])
                # 标题用精确发布地 (最新那站): 省写省, 区/县写 通化+区/县
                place = precise_place(info["stations"][0])
                tag = "持续中" if reason == "持续提醒" else "新预警"
                _pub = info['time'][5:16].replace('/','-') if len(info['time']) >= 16 else _txt(info['time'])
                # 正文: 地点补充(多站列举/省级写覆盖城市, 单站本地不重复) /
                # 描述只写一句一行(<=20字) / 状态。不重复标题/副标题已有的信息。
                l1 = _stations_line(info["stations"], matched)
                l2 = NMC_DESC.get(wtype, "天气出现异常，出门留意变化注意安全")
                l3 = tag if ns == 1 else f"共{ns}地，{tag}"
                sent_ok = bark(fmt_title(place, f"{wtype}{color}色预警", prefix="⚠️"),
                    f"{_pub}发布",
                        l1, l2, l3,
                            icon=NMC_ICON.get(wtype, "warning"), level=level, sound=sound, group="alert",
                                url="http://www.nmc.cn/publish/alarm.html")
                print(f"[NMC] {key} {reason} ({ns}台站)")

            if need_push and not sent_ok:
                # 推失败不更新记录, 下一分钟按新预警重试, 不把没发出的标成已发
                print(f"[NMC] {key} 推送失败, 下一分钟重试")
                continue
            pushed[key] = {"issuetime": info["time"],
                           "last_push": now if need_push else prev.get("last_push", now)}
            if need_push and persist:
                # 发完立刻落盘, 即使后面进程提前退出, 已发标记也不会丢, 下一分钟不会再发一次
                # (跟早报/晚报/check_weather 同一个做法)
                s["nmc_pushed"] = pushed
                persist(s)

        # 别因为某次 API 分页/波动暂时没返回就删状态, 否则下次一出现就当成新预警重推
        # (2026-11-14 07:50 大雾黄, 07:55 推过一次, 14:10 又以"新预警"重推了一次)。
        # 解除后重发的预警靠 issuetime 变化识别, 所以旧记录留着, 状态文件只有几个 key, 不会膨胀。
        s["nmc_pushed"] = pushed
    except Exception as e:
        print(f"[NMC ERR] {e}")

# ---------- 地震 ----------
def _eq_level(mag, intensity, dist):
    """分级:
    critical(3响): 威胁到安全的 - M>=9无限制 / M>=8<=800km / M>=7<=300km / M>=6<=100km / M>=5<=50km / M>=4<=50km
    timeSensitive(1响): 大地震无论多远至少通知 - M>=7无上限 / 见下
    """
    # critical: 强响
    # 超强震(灾难级)无距离限制, 必须提醒
    if mag >= 9.0:
        return "critical", "alarm", "超级强震"
    if mag >= 8.0 and dist <= 800:
        return "critical", "alarm", "强震M"
    if mag >= 7.0 and dist <= 300:
        return "critical", "alarm", "强震M"
    if mag >= 6.0 and dist <= 100:
        return "critical", "alarm", "强震M"
    if mag >= 5.0 and dist <= 50:
        return "critical", "alarm", "当地强震"
    if mag >= 4.0 and dist <= 50:
        return "critical", "alarm", "当地地震"
    # timeSensitive: 轻响
    # 7级以上破坏性大地震, 无论多远都至少通知
    if mag >= 8.0 and dist > 800:
        return "timeSensitive", "update", "远强震"
    if mag >= 7.0 and dist > 300:
        return "timeSensitive", "update", "大地震"
    if mag >= 6.0 and dist <= 800:
        return "timeSensitive", "update", "远强震"
    if mag >= 5.0 and dist <= 500:
        return "timeSensitive", "update", "中强震"
    if mag >= 4.0 and dist <= 500:
        return "timeSensitive", "update", "有感地震"
    if mag >= 3.0 and dist <= 500:
        return "timeSensitive", "update", "附近地震"
    return None

def check_earthquake(s):
    try:
        e = http_get_json("https://api.wolfx.jp/cenc_eew.json")
        eid = e.get("EventID",""); last = s.get("last_eew_id","")
        if eid and eid != last:
            s["last_eew_id"] = eid
            if last:
                mag=float(e.get("Magnitude") or 0)
                elat=float(e.get("Latitude") or 0); elon=float(e.get("Longitude") or 0)
                name, dist = nearest_loc(elat, elon)
                _other = other_loc(name)
                other_dist = hav(_other["lat"], _other["lon"], elat, elon)
                intensity = float(e.get("MaxIntensity") or 0)
                lvl = _eq_level(mag, intensity, dist)
                if lvl:
                    level, sound, tag = lvl
                    t = str(e.get("OriginTime",""))
                    epi = _txt(e.get("HypoCenter"))
                    sub, l1, l2, l3 = eq_short(name, t, dist, e.get('Depth','?'),
                                               intensity, "CENC EEW", epi)
                    bark(_eq_title(_eq_place(epi), tag, mag, level),
                         sub, l1, l2, l3,
                         icon="earthquake", level=level, sound=sound, group="eq",
                         url="https://news.ceic.ac.cn/")
    except Exception as e: print(f"[EQ EEW ERR] {e}")

    try:
        eq = http_get_json("https://api.wolfx.jp/cenc_eqlist.json")
        latest = eq.get("No1",{}); eid = latest.get("EventID","")
        last = s.get("last_eq_id","")
        if eid and eid != last:
            s["last_eq_id"] = eid
            if last:
                mag=float(latest.get("magnitude") or 0)
                elat=float(latest.get("latitude") or 0); elon=float(latest.get("longitude") or 0)
                name, dist = nearest_loc(elat, elon)
                _other = other_loc(name)
                other_dist = hav(_other["lat"], _other["lon"], elat, elon)
                intensity = float(latest.get("intensity") or 0)
                lvl = _eq_level(mag, intensity, dist)
                if lvl:
                    level, sound, tag = lvl
                    t = str(latest.get("time",""))
                    _src = 'CENC速报'
                    epi = _txt(latest.get("location") or latest.get("placeName"))
                    sub, l1, l2, l3 = eq_short(name, t, dist, latest.get('depth','?'),
                                               latest.get('intensity') if latest.get('intensity') else '?',
                                                   _src, epi)
                    bark(_eq_title(_eq_place(epi), tag, mag, level),
                         sub, l1, l2, l3,
                         icon="earthquake", level=level, sound=sound, group="eq",
                         url="https://news.ceic.ac.cn/")
    except Exception as e: print(f"[EQ LIST ERR] {e}")

    try:
        j = http_get_json("https://api.wolfx.jp/jma_eqlist.json")
        latest = j.get("No1",{}); info=(latest.get("info") or "").strip()
        last = s.get("last_tsunami_info","")
        is_warn = bool(info and ("大津波警報" in info or "津波警報" in info
                                or "津波注意報" in info or "津波予報" in info))
        if is_warn and info != last:
            s["last_tsunami_info"] = info
            # 触发条件不变: 只有 JMA 文本里含警报/注意报/预报字样才推, 仍为 critical
            bark(fmt_title("海啸", "海啸预警", prefix="🚨"),
                _txt(latest.get('location','?')),
                    f"M{_txt(latest.get('magnitude','?'))}, 震度{_txt(latest.get('shindo','?'))}",
                        "海啸警报已发布, 远离海边",
                            "来源: 日本气象厅",
                            icon="tsunami", level="critical", sound="alarm", group="tsunami",
                                url="https://www.jma.go.jp/jma/index.html")
        elif info:
            s["last_tsunami_info"] = info
    except Exception as e: print(f"[TSUNAMI ERR] {e}")

    # USGS 全球地震(官方, 覆盖全球)
    try:
        d = http_get_json("https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_hour.geojson")
        feats = d.get("features", [])
        last = s.get("last_usgs","")
        for f in feats:  # 按时间新→旧
            fid = f.get("id","")
            if not fid or fid == last:
                continue
            p = f.get("properties",{})
            mag = float(p.get("mag") or 0)
            if mag < 3.0:
                continue
            coords = f.get("geometry",{}).get("coordinates",[])
            if len(coords) < 2:
                continue
            elon, elat = coords[0], coords[1]
            dist = min(hav(loc["lat"], loc["lon"], elat, elon) for loc in LOCATIONS)
            lvl = _eq_level(mag, 0, dist)
            if not lvl:
                continue
            level, sound, tag = lvl
            name, dmin = nearest_loc(elat, elon)
            _other = other_loc(name)
            other_dist = hav(_other["lat"], _other["lon"], elat, elon)
            t = p.get("time") or 0
            # 原代码把毫秒时间戳当秒算 UTC 小时, 是错的; 改为毫秒转 UTC 日期时间
            try:
                hh = datetime.datetime.fromtimestamp(
                    t / 1000, tz=datetime.timezone.utc).strftime("%m-%d %H:%M UTC")
            except Exception:
                hh = "?"
            epi = _txt(p.get("place"))
            sub, l1, l2, l3 = eq_short(name, hh, dmin,
                                               coords[2] if len(coords) >= 3 else '?',
                                                   '?', "USGS", epi)
            bark(_eq_title(_eq_place(epi), tag, mag, level),
                 sub, l1, l2, l3,
                 icon="earthquake", level=level, sound=sound, group="eq",
                 url="https://earthquake.usgs.gov/")
            s["last_usgs"] = fid
            break  # 每轮只推最新一条
    except Exception as e: print(f"[USGS ERR] {e}")

# ---------- 存活/心跳 ----------
def check_watchdog(s):
    """存活检查, 由 watchdog workflow 每 5 分钟跑一次.
    判断依据: state.json 里 heartbeat.last_ok (每次 earthquake/weather 成功跑完才写).
    防误报:
      - 年龄 <=15 分钟: 正常, stale 计数清零, 不推
      - 年龄 >15 分钟: 只记一次 stale, 不立刻推
      - 连续 2 次 stale 且距上次提醒 >1 小时: 才发 1 条 timeSensitive,
        绝不用 critical; 之后 1 小时内不再重复提醒
    watchdog 本身也可能因 GitHub 故障跑不起来, 所以它只能发现"调用方停了 /
    状态回写断了"这类静默停摆, 不能替代 GitHub 状态页.
    """
    hb = s.get("heartbeat", {}) or {}
    last_ok = hb.get("last_ok", "")
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        last_dt = datetime.datetime.fromisoformat(last_ok.replace("Z", "+00:00"))
        age_min = (now - last_dt).total_seconds() / 60
    except Exception:
        age_min = 9999  # 从没有成功过: 按 stale 处理, 但仍要过 2 次确认
        last_dt = None
    wd = s.setdefault("watchdog", {"stale_checks": 0, "last_alert": 0})
    now_ts = now.timestamp()
    if age_min <= 15:
        if wd.get("stale_checks"):
            print(f"[WATCHDOG] 恢复正常, 上次成功 {last_ok} ({age_min:.1f}分钟前)")
        wd["stale_checks"] = 0
        return
    wd["stale_checks"] = int(wd.get("stale_checks", 0)) + 1
    print(f"[WATCHDOG] stale {wd['stale_checks']} 次, 上次成功 {last_ok or '无'} ({age_min:.0f}分钟前)")
    if wd["stale_checks"] >= 2 and now_ts - float(wd.get("last_alert", 0)) > 3600:
        wd["last_alert"] = now_ts
        bark(fmt_title("系统", "预警系统存活异常", prefix="⚠️"),
            f"{(now + datetime.timedelta(hours=8)).strftime('%m-%d %H:%M')}",
                f"上次成功{fmt_iso_bj(last_ok)}",
                    f"已停{age_min:.0f}分钟, 请检查调用方",
                        icon="system", level="timeSensitive", group="sys",
                            url="https://github.com/qq2641205717-tech/bark-alert/actions")

# ---------- 入口 ----------
if __name__=="__main__":
    mode=sys.argv[1] if len(sys.argv)>1 else "all"
    if mode == "watchdog":
        # watchdog 只写 wd_state.json, 心跳从 wx/eq 两个文件里取最新的
        STATE_FILE = state_file_for("watchdog")
        s = load_watchdog_state()
        check_watchdog(s)
        save_state(s)
    elif mode in ("morning", "evening"):
        # 以前这里是直接调 morning_forecast()/evening_forecast(), 不经过
        # 去重, 外部每分钟调一次就会每分钟发一次。现在走同一套去重:
        # 只在当天没发过时发, 发完立刻落盘到 wx_state.json。
        STATE_FILE = state_file_for("weather")
        s = load_state_for_mode("weather")
        if mode == "morning":
            send_morning_if_due(s, persist=save_state)
        else:
            send_evening_if_due(s, persist=save_state)
        s["heartbeat"] = {
            "last_ok": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": mode,
        }
        save_state(s)
    else:
        # weather / earthquake / all: 各模式只读、只写自己的状态文件
        STATE_FILE = state_file_for(mode)
        s = load_state_for_mode(mode) if mode in _MODE_STATE_FILE else load_state()
        if mode in ("earthquake","all"): check_earthquake(s)
        if mode in ("weather","all"):
            check_weather(s, persist=save_state)
            check_nmc_alerts(s, persist=save_state)
        # 每次成功跑完 (各源内部失败已分别捕获, 不影响整轮) 写心跳, 供 watchdog 用
        s["heartbeat"] = {
            "last_ok": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": mode,
        }
        save_state(s)
    print(f"[OK] {mode} @ {datetime.datetime.now()}")
