"""
PHANTOM NEXUS v7.0 — Auto-aprendizaje + Backtesting + Reporte diario
El bot evalúa sus señales, aprende de errores y ajusta sus parámetros solo
"""
import ccxt, pandas as pd, ta, asyncio, json, os, urllib.request, ssl, certifi, re
from datetime import datetime, timedelta
from telegram import Bot

TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
ANTHROPIC_KEY    = os.environ.get("ANTHROPIC_KEY", "")
SYMBOL           = "BTC/USDT"
ESTADO_FILE      = "ultimo_estado.json"
HISTORIAL_FILE   = "historial_senales.json"
PARAMS_FILE      = "parametros.json"
EVAL_HORAS       = 8  # evaluar señal 8 horas después

# ── Parámetros adaptativos (se ajustan solos) ──
PARAMS_DEFAULT = {
    "rsi_long":        38.0,
    "rsi_short":       62.0,
    "ballena_x":       3.0,
    "atr_sl":          1.8,
    "atr_tp1":         2.2,
    "atr_tp2":         4.0,
    "min_score_envio": 35,
    "version":         "7.0",
    "total_senales":   0,
    "ganadoras":       0,
    "perdedoras":      0,
    "winrate":         0.0,
}

def cargar_params():
    if os.path.exists(PARAMS_FILE):
        with open(PARAMS_FILE) as f:
            p = json.load(f)
            for k, v in PARAMS_DEFAULT.items():
                if k not in p: p[k] = v
            return p
    return PARAMS_DEFAULT.copy()

def guardar_params(p):
    with open(PARAMS_FILE, "w") as f: json.dump(p, f, indent=2)

def cargar_historial():
    if os.path.exists(HISTORIAL_FILE):
        with open(HISTORIAL_FILE) as f: return json.load(f)
    return []

def guardar_historial(h):
    with open(HISTORIAL_FILE, "w") as f: json.dump(h, f, indent=2)

# ─────────────────────────────────────────
# EXCHANGES
# ─────────────────────────────────────────
def exchange_spot():
    return ccxt.binance({"enableRateLimit": True})

def exchange_futures():
    return ccxt.binance({"enableRateLimit": True, "options": {"defaultType": "future"}})

def velas(ex, tf, n=250):
    d = ex.fetch_ohlcv(SYMBOL, tf, limit=n)
    df = pd.DataFrame(d, columns=["ts","open","high","low","close","vol"])
    df["ts"] = pd.to_datetime([x[0] for x in d], unit="ms")
    return df

def indicadores(df):
    df["rsi"]    = ta.momentum.RSIIndicator(df["close"], 14).rsi()
    df["ema21"]  = ta.trend.EMAIndicator(df["close"], 21).ema_indicator()
    df["ema50"]  = ta.trend.EMAIndicator(df["close"], 50).ema_indicator()
    df["ema200"] = ta.trend.EMAIndicator(df["close"], 200).ema_indicator()
    df["atr"]    = ta.volatility.AverageTrueRange(df["high"],df["low"],df["close"],14).average_true_range()
    df["macd_h"] = ta.trend.MACD(df["close"]).macd_diff()
    bb           = ta.volatility.BollingerBands(df["close"], 20, 2)
    df["bb_low"] = bb.bollinger_lband()
    df["bb_hi"]  = bb.bollinger_hband()
    df["vol_ma"] = df["vol"].rolling(20).mean()
    return df

def detectar_ballena(df, ballena_x):
    u = df.iloc[-1]
    ratio = u["vol"] / u["vol_ma"] if u["vol_ma"] > 0 else 1.0
    if ratio >= ballena_x:
        return True, round(ratio,1), "compradora" if u["close"]>u["open"] else "vendedora"
    return False, round(ratio,1), "neutro"

def obtener_funding(ex_f):
    try:
        d = ex_f.fetch_funding_rate("BTC/USDT:USDT")
        return float(d.get("fundingRate", 0) or 0)
    except: return 0.0

def detectar_obs(df, lookback=30):
    obs_a, obs_b = [], []
    sub = df.iloc[-lookback:]
    for i in range(2, len(sub)-1):
        v, s = sub.iloc[i], sub.iloc[i+1]
        if v["close"]<v["open"] and s["close"]>s["open"] and s["close"]-s["open"]>v["atr"]*0.8:
            obs_a.append({"top": v["open"], "bottom": v["close"]})
        if v["close"]>v["open"] and s["close"]<s["open"] and s["open"]-s["close"]>v["atr"]*0.8:
            obs_b.append({"top": v["close"], "bottom": v["open"]})
    return obs_a[-3:], obs_b[-3:]

def detectar_fvg(df, lookback=50):
    fa, fb = [], []
    sub = df.iloc[-lookback:]
    for i in range(1, len(sub)-1):
        p, n = sub.iloc[i-1], sub.iloc[i+1]
        if n["low"]  > p["high"]: fa.append({"top": n["low"],  "bottom": p["high"]})
        if n["high"] < p["low"]:  fb.append({"top": p["low"],  "bottom": n["high"]})
    return fa[-3:], fb[-3:]

def detectar_estructura(df, lookback=50):
    sub    = df.iloc[-lookback:].reset_index(drop=True)
    precio = sub["close"].iloc[-1]
    shi = max(sub["high"].values[-20:]); slo = min(sub["low"].values[-20:])
    phi = max(sub["high"].values[-40:-20]); plo = min(sub["low"].values[-40:-20])
    bos   = "ALCISTA" if precio>shi and shi>phi else "BAJISTA" if precio<slo and slo<plo else None
    choch = "ALCISTA" if precio>phi and precio<shi else "BAJISTA" if precio<plo and precio>slo else None
    return choch, bos, shi, slo

def fibonacci(df, lookback=60):
    sub = df.iloc[-lookback:]
    hi, lo = sub["high"].max(), sub["low"].min()
    r = hi - lo
    return {"0.236":hi-r*0.236,"0.382":hi-r*0.382,"0.5":hi-r*0.5,
            "0.618":hi-r*0.618,"0.786":hi-r*0.786}, hi, lo

def fib_cercano(precio, niveles, atr):
    for n, v in niveles.items():
        if abs(precio-v) < atr*0.5: return n, v
    return None, None

def bias_tf(df, nombre):
    u = df.iloc[-1]; p = u["close"]
    b = "ALCISTA" if u["ema21"]>u["ema50"] and p>u["ema21"] else \
        "BAJISTA" if u["ema21"]<u["ema50"] and p<u["ema21"] else "NEUTRO"
    return {"tf":nombre,"bias":b,"rsi":u["rsi"],"ema21":u["ema21"],"ema50":u["ema50"]}

def obtener_noticias():
    ctx = ssl.create_default_context(cafile=certifi.where())
    noticias = []
    feeds = [
        "https://feeds.feedburner.com/CoinDesk",
        "https://cryptopanic.com/news/rss/",
        "https://cointelegraph.com/rss",
    ]
    for url in feeds:
        try:
            req  = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            resp = urllib.request.urlopen(req, context=ctx, timeout=8)
            html = resp.read().decode("utf-8", errors="ignore")
            titulos = re.findall(r"<title><!\[CDATA\[(.*?)\]\]></title>", html)
            if not titulos: titulos = re.findall(r"<title>(.*?)</title>", html)
            for t in titulos[1:6]:
                t = t.strip()
                if t and len(t) > 10: noticias.append(t)
            if len(noticias) >= 8: break
        except: continue
    return noticias[:8] if noticias else ["Sin noticias disponibles"]

def obtener_fear_greed():
    try:
        ctx  = ssl.create_default_context(cafile=certifi.where())
        resp = urllib.request.urlopen("https://api.alternative.me/fng/?limit=1", context=ctx, timeout=8)
        data = json.loads(resp.read())
        return int(data["data"][0]["value"]), data["data"][0]["value_classification"]
    except: return 50, "Neutral"

def analizar(df15m, df1h, df4h, df1d, funding, ballena, b_ratio, b_dir, params):
    u4, u1d = df4h.iloc[-1], df1d.iloc[-1]
    precio, atr = u4["close"], u4["atr"]
    score, razones, dir_ = 0, [], "NEUTRO"

    b15=bias_tf(df15m,"15m"); b1h=bias_tf(df1h,"1H")
    b4h=bias_tf(df4h,"4H");   b1d=bias_tf(df1d,"1D")
    alcs=[b15["bias"],b1h["bias"],b4h["bias"],b1d["bias"]].count("ALCISTA")
    bajs=[b15["bias"],b1h["bias"],b4h["bias"],b1d["bias"]].count("BAJISTA")

    if alcs>=3:   score+=20; dir_="LONG";  razones.append(f"Multi-TF alcista ({alcs}/4)")
    elif bajs>=3: score+=20; dir_="SHORT"; razones.append(f"Multi-TF bajista ({bajs}/4)")
    else:         razones.append(f"Multi-TF mixto ({alcs} alc, {bajs} baj)")

    rsi4h, rsi1d = u4["rsi"], u1d["rsi"]
    if rsi4h < params["rsi_long"]:
        score+=20; razones.append(f"RSI 4H sobrevendido ({rsi4h:.1f})")
        if dir_=="NEUTRO": dir_="LONG"
        if rsi1d<45: score+=8; razones.append(f"RSI 1D confirma ({rsi1d:.1f})")
    elif rsi4h > params["rsi_short"]:
        score+=20; razones.append(f"RSI 4H sobrecomprado ({rsi4h:.1f})")
        if dir_=="NEUTRO": dir_="SHORT"
        if rsi1d>55: score+=8; razones.append(f"RSI 1D confirma ({rsi1d:.1f})")
    else: razones.append(f"RSI neutro ({rsi4h:.1f})")

    if ballena:
        score+=20; razones.append(f"BALLENA {b_dir.upper()} — {b_ratio}x")
        if dir_=="NEUTRO": dir_="LONG" if b_dir=="compradora" else "SHORT"

    if funding > 0.001:
        score+=10; razones.append(f"Funding alto ({funding*100:.4f}%) — presión SHORT")
        if dir_=="NEUTRO": dir_="SHORT"
    elif funding < -0.001:
        score+=10; razones.append(f"Funding negativo ({funding*100:.4f}%) — presión LONG")
        if dir_=="NEUTRO": dir_="LONG"
    else: razones.append(f"Funding neutro ({funding*100:.4f}%)")

    obs_a,obs_b = detectar_obs(df4h)
    obs_txt = ""
    for ob in obs_a:
        if ob["bottom"]<=precio<=ob["top"]*1.005:
            score+=15; razones.append(f"OB alcista (${ob['bottom']:,.0f}–${ob['top']:,.0f})")
            if dir_=="NEUTRO": dir_="LONG"; break
    for ob in obs_b:
        if ob["bottom"]*0.995<=precio<=ob["top"]:
            score+=15; razones.append(f"OB bajista (${ob['bottom']:,.0f}–${ob['top']:,.0f})")
            if dir_=="NEUTRO": dir_="SHORT"; break
    if obs_a: obs_txt+=f"\n  · OB Alcista: ${obs_a[-1]['bottom']:,.0f}–${obs_a[-1]['top']:,.0f}"
    if obs_b: obs_txt+=f"\n  · OB Bajista: ${obs_b[-1]['bottom']:,.0f}–${obs_b[-1]['top']:,.0f}"

    fa,fb = detectar_fvg(df4h)
    for f in fa:
        if f["bottom"]<=precio<=f["top"]:
            score+=12; razones.append(f"FVG alcista (${f['bottom']:,.0f}–${f['top']:,.0f})")
            if dir_=="NEUTRO": dir_="LONG"; break
    for f in fb:
        if f["bottom"]<=precio<=f["top"]:
            score+=12; razones.append(f"FVG bajista (${f['bottom']:,.0f}–${f['top']:,.0f})")
            if dir_=="NEUTRO": dir_="SHORT"; break

    choch,bos,shi,slo = detectar_estructura(df4h)
    if bos=="ALCISTA":    score+=12; razones.append(f"BOS alcista (${shi:,.0f})"); dir_=dir_ if dir_!="NEUTRO" else "LONG"
    elif bos=="BAJISTA":  score+=12; razones.append(f"BOS bajista (${slo:,.0f})"); dir_=dir_ if dir_!="NEUTRO" else "SHORT"
    if choch=="ALCISTA":  score+=8;  razones.append("CHoCH alcista")
    elif choch=="BAJISTA":score+=8;  razones.append("CHoCH bajista")

    fibs,fhi,flo = fibonacci(df4h)
    fn,fv = fib_cercano(precio,fibs,atr)
    if fn:
        pts = 12 if fn in ["0.382","0.5","0.618"] else 6
        score+=pts; razones.append(f"Fib {fn}{'(Golden Zone)' if fn in ['0.382','0.5','0.618'] else ''} ${fv:,.0f}")

    if dir_=="LONG":
        if precio>u4["ema21"]:       score+=4; razones.append("Sobre EMA21")
        if u4["ema21"]>u4["ema50"]:  score+=4; razones.append("EMA21>EMA50")
        if precio>u4["ema200"]:      score+=4; razones.append("Sobre EMA200")
        if b1d["bias"]=="ALCISTA":   score+=8; razones.append("Macro 1D alcista")
        sl  = precio - atr*params["atr_sl"]
        tp1 = precio + atr*params["atr_tp1"]
        tp2 = precio + atr*params["atr_tp2"]
    elif dir_=="SHORT":
        if precio<u4["ema21"]:       score+=4; razones.append("Bajo EMA21")
        if u4["ema21"]<u4["ema50"]:  score+=4; razones.append("EMA21<EMA50")
        if precio<u4["ema200"]:      score+=4; razones.append("Bajo EMA200")
        if b1d["bias"]=="BAJISTA":   score+=8; razones.append("Macro 1D bajista")
        sl  = precio + atr*params["atr_sl"]
        tp1 = precio - atr*params["atr_tp1"]
        tp2 = precio - atr*params["atr_tp2"]
    else:
        sl  = precio - atr*params["atr_sl"]
        tp1 = precio + atr*params["atr_tp1"]
        tp2 = precio + atr*params["atr_tp2"]

    score = max(0, min(100, score))
    rr    = round(abs(tp1-precio)/max(abs(precio-sl),1), 1)

    return {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "precio":precio,"rsi4h":rsi4h,"rsi1d":rsi1d,
        "ema21":u4["ema21"],"ema50":u4["ema50"],"ema200":u4["ema200"],
        "atr":atr,"bb_low":u4["bb_low"],"bb_hi":u4["bb_hi"],"macd_h":u4["macd_h"],
        "dir":dir_,"score":score,"razones":razones,
        "sl":sl,"tp1":tp1,"tp2":tp2,"rr":rr,
        "macro":b1d["bias"],"swing_hi":shi,"swing_lo":slo,
        "fib_hi":fhi,"fib_lo":flo,"obs_txt":obs_txt,
        "funding":funding,"ballena":ballena,"b_ratio":b_ratio,"b_dir":b_dir,
        "b15":b15,"b1h":b1h,"b4h":b4h,"b1d":b1d,
    }

# ── AUTO-APRENDIZAJE: evaluar señales pasadas ──
def evaluar_senales_pasadas(precio_actual, params):
    historial = cargar_historial()
    ahora     = datetime.now()
    ajustes   = []
    ganadoras_nuevas = 0
    perdedoras_nuevas = 0

    for s in historial:
        if s.get("evaluada"): continue
        ts_senal = datetime.fromisoformat(s["ts"])
        if (ahora - ts_senal).total_seconds() < EVAL_HORAS * 3600: continue

        precio_entrada = s["precio"]
        tp1            = s["tp1"]
        sl             = s["sl"]
        dir_           = s["dir"]

        # Simular resultado con precio actual
        if dir_ == "LONG":
            ganadora = precio_actual >= tp1
            perdedora = precio_actual <= sl
        elif dir_ == "SHORT":
            ganadora = precio_actual <= tp1
            perdedora = precio_actual >= sl
        else:
            s["evaluada"] = True
            continue

        if ganadora:
            s["resultado"] = "GANADORA"
            s["evaluada"]  = True
            ganadoras_nuevas += 1
            ajustes.append("ganadora")
        elif perdedora:
            s["resultado"] = "PERDEDORA"
            s["evaluada"]  = True
            perdedoras_nuevas += 1
            ajustes.append("perdedora")

    guardar_historial(historial)

    # Ajustar parámetros según winrate
    if ajustes:
        params["total_senales"] += len(ajustes)
        params["ganadoras"]     += ganadoras_nuevas
        params["perdedoras"]    += perdedoras_nuevas
        if params["total_senales"] > 0:
            params["winrate"] = round(params["ganadoras"] / params["total_senales"] * 100, 1)

        # Si winrate < 40% → ser más conservador (subir umbral RSI)
        if params["winrate"] < 40 and params["total_senales"] >= 5:
            params["rsi_long"]  = max(30, params["rsi_long"] - 1)
            params["rsi_short"] = min(70, params["rsi_short"] + 1)
            params["min_score_envio"] = min(60, params["min_score_envio"] + 5)
            ajustes.append("AJUSTE: más conservador")

        # Si winrate > 65% → ser más agresivo
        elif params["winrate"] > 65 and params["total_senales"] >= 5:
            params["rsi_long"]  = min(42, params["rsi_long"] + 1)
            params["rsi_short"] = max(58, params["rsi_short"] - 1)
            params["min_score_envio"] = max(25, params["min_score_envio"] - 5)
            ajustes.append("AJUSTE: más agresivo")

        guardar_params(params)

    return ganadoras_nuevas, perdedoras_nuevas, ajustes

# ── REPORTE DIARIO ──
async def reporte_diario(bot, params):
    historial  = cargar_historial()
    evaluadas  = [s for s in historial if s.get("evaluada")]
    ganadoras  = [s for s in evaluadas if s.get("resultado") == "GANADORA"]
    perdedoras = [s for s in evaluadas if s.get("resultado") == "PERDEDORA"]
    pendientes = [s for s in historial if not s.get("evaluada")]
    winrate    = params["winrate"]

    emoji_wr = "🟢" if winrate >= 55 else "🔴" if winrate < 40 else "🟡"

    msg = f"""📊 *PHANTOM NEXUS v7.0 — Reporte Diario*
━━━━━━━━━━━━━━━━━━━━
🤖 *Rendimiento del bot:*
  · Total señales evaluadas: {len(evaluadas)}
  · Ganadoras: {len(ganadoras)} ✅
  · Perdedoras: {len(perdedoras)} ❌
  · Pendientes: {len(pendientes)} ⏳
  · Win Rate: {emoji_wr} *{winrate}%*
━━━━━━━━━━━━━━━━━━━━
⚙️ *Parámetros actuales (auto-ajustados):*
  · RSI Long: < {params["rsi_long"]:.0f}
  · RSI Short: > {params["rsi_short"]:.0f}
  · Score mínimo para señal: {params["min_score_envio"]}
  · ATR Stop Loss: {params["atr_sl"]}x
  · ATR TP1: {params["atr_tp1"]}x
  · Ballena detector: {params["ballena_x"]}x volumen
━━━━━━━━━━━━━━━━━━━━
🕐 {datetime.now().strftime("%Y-%m-%d %H:%M")} · Phantom Nexus v7.0"""

    await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=msg, parse_mode="Markdown")
    print("Reporte diario enviado.")

def narrativa_ia(s, noticias, fg_valor, fg_texto, params):
    prompt = f"""Eres un analista experto de Bitcoin con 10 años de experiencia institucional.
Analiza estos datos y escribe una narrativa de 4-5 líneas en español, directa y profesional.
Menciona si las noticias apoyan o contradicen la señal. Sé específico con precios.
El bot tiene winrate actual de {params["winrate"]}% — menciónalo si es relevante.

DATOS TÉCNICOS: Precio ${s["precio"]:,.2f} | {s["dir"]} Score:{s["score"]}/100
RSI 4H:{s["rsi4h"]:.1f} RSI 1D:{s["rsi1d"]:.1f} | Macro:{s["macro"]}
Multi-TF: 15m={s["b15"]["bias"]} 1H={s["b1h"]["bias"]} 4H={s["b4h"]["bias"]} 1D={s["b1d"]["bias"]}
Funding:{s["funding"]*100:+.4f}% | Ballena:{"SÍ-"+s["b_dir"]+str(s["b_ratio"])+"x" if s["ballena"] else "No"}
SENTIMENT: Fear&Greed {fg_valor}/100 — {fg_texto}
NOTICIAS: {" | ".join(noticias[:4])}
NIVELES: SL ${s["sl"]:,.0f} TP1 ${s["tp1"]:,.0f} TP2 ${s["tp2"]:,.0f}
CONFLUENCIAS: {", ".join(s["razones"])}

Solo el análisis narrativo. Sin títulos. Máximo 5 líneas."""

    try:
        ctx  = ssl.create_default_context(cafile=certifi.where())
        body = json.dumps({
            "model": "claude-sonnet-4-20250514",
            "max_tokens": 400,
            "messages": [{"role": "user", "content": prompt}]
        }).encode()
        req  = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=body,
            headers={"Content-Type":"application/json",
                     "anthropic-version":"2023-06-01","x-api-key":ANTHROPIC_KEY}
        )
        resp = urllib.request.urlopen(req, context=ctx, timeout=20)
        return json.loads(resp.read())["content"][0]["text"].strip()
    except Exception as e:
        return f"Señal {s['dir']} con score {s['score']}/100. {', '.join(s['razones'][:3])}."

def ico_bias(b): return "🟢" if b=="ALCISTA" else "🔴" if b=="BAJISTA" else "⚪️"
def fg_emoji(v): return "😱 Miedo Extremo" if v<=25 else "😰 Miedo" if v<=45 else "😐 Neutral" if v<=55 else "😊 Codicia" if v<=75 else "🤑 Codicia Extrema"

def mensaje(s, narrativa, noticias, fg_valor, params):
    ico    = {"LONG":"🟢","SHORT":"🔴","NEUTRO":"⚪️"}.get(s["dir"],"⚪️")
    fuerza = "FUERTE ⚡️" if s["score"]>=75 else "MODERADA" if s["score"]>=55 else "DÉBIL" if s["score"]>=35 else "SIN SEÑAL"
    alerta = "\n🚨 *SEÑAL DE ALTA CONFIANZA* 🚨" if s["score"]>=75 else ""
    ballena_txt = f"\n🐋 *BALLENA {s['b_dir'].upper()}* — {s['b_ratio']}x" if s["ballena"] else ""
    razones_txt = "\n".join([f"  · {r}" for r in s["razones"]])
    noticias_txt = "\n".join([f"  · {n[:65]}..." if len(n)>65 else f"  · {n}" for n in noticias[:3]])
    wr_txt = f" | WR:{params['winrate']}%" if params["total_senales"] > 0 else ""

    return f"""{ico} *PHANTOM NEXUS v7.0 — {s["dir"]} {fuerza}*{alerta}{ballena_txt}
━━━━━━━━━━━━━━━━━━━━
📌 BTC/USDT  💰 *${s["precio"]:,.2f}*  🎯 *{s["score"]}/100*{wr_txt}
━━━━━━━━━━━━━━━━━━━━
🤖 *Análisis IA:*
{narrativa}
━━━━━━━━━━━━━━━━━━━━
📰 *Noticias:*
{noticias_txt}
━━━━━━━━━━━━━━━━━━━━
😱 *Sentiment:* Fear & Greed {fg_valor}/100 — {fg_emoji(fg_valor)}
━━━━━━━━━━━━━━━━━━━━
🕐 *Multi-TF:*
  {ico_bias(s["b15"]["bias"])} 15m RSI:{s["b15"]["rsi"]:.0f} {s["b15"]["bias"]}
  {ico_bias(s["b1h"]["bias"])} 1H  RSI:{s["b1h"]["rsi"]:.0f} {s["b1h"]["bias"]}
  {ico_bias(s["b4h"]["bias"])} 4H  RSI:{s["b4h"]["rsi"]:.0f} {s["b4h"]["bias"]}
  {ico_bias(s["b1d"]["bias"])} 1D  RSI:{s["b1d"]["rsi"]:.0f} {s["b1d"]["bias"]}
━━━━━━━━━━━━━━━━━━━━
📊 *Indicadores:*
  · EMA21:${s["ema21"]:,.0f} EMA50:${s["ema50"]:,.0f} EMA200:${s["ema200"]:,.0f}
  · ATR:${s["atr"]:,.0f} BB:${s["bb_low"]:,.0f}–${s["bb_hi"]:,.0f}
  · Funding:{s["funding"]*100:+.4f}% Vol:{s["b_ratio"]}x
━━━━━━━━━━━━━━━━━━━━
🏛 *SMC:* High:${s["swing_hi"]:,.0f} Low:${s["swing_lo"]:,.0f}{s["obs_txt"]}
━━━━━━━━━━━━━━━━━━━━
🧠 *Confluencias ({s["score"]}/100):*
{razones_txt}
━━━━━━━━━━━━━━━━━━━━
📐 *Niveles:*
  🛑 SL:${s["sl"]:,.0f}  ✅ TP1:${s["tp1"]:,.0f}  🚀 TP2:${s["tp2"]:,.0f}  ⚖️ 1:{s["rr"]}
━━━━━━━━━━━━━━━━━━━━
🕐 {s["ts"]} · Phantom Nexus v7.0"""

def cargar_estado():
    if os.path.exists(ESTADO_FILE):
        with open(ESTADO_FILE) as f: return json.load(f)
    return {}

async def ciclo(ex_s, ex_f, params, bot, ultimo_reporte):
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] Ciclo v7.0...")

    df15m = indicadores(velas(ex_s,"15m",100))
    df1h  = indicadores(velas(ex_s,"1h",200))
    df4h  = indicadores(velas(ex_s,"4h",250))
    df1d  = indicadores(velas(ex_s,"1d",200))
    funding        = obtener_funding(ex_f)
    ballena,br,bd  = detectar_ballena(df15m, params["ballena_x"])
    s              = analizar(df15m,df1h,df4h,df1d,funding,ballena,br,bd,params)

    precio_actual = s["precio"]

    # Evaluar señales pasadas y aprender
    gan, per, ajustes = evaluar_senales_pasadas(precio_actual, params)
    if gan or per:
        print(f"  Evaluadas: {gan} ganadoras, {per} perdedoras | WR: {params['winrate']}%")
        if any("AJUSTE" in a for a in ajustes):
            print(f"  Parámetros ajustados automáticamente")

    print(f"  {s['dir']} | Score:{s['score']} | RSI:{s['rsi4h']:.1f} | WR:{params['winrate']}%")

    noticias       = obtener_noticias()
    fg_valor, fg_t = obtener_fear_greed()
    narrativa      = narrativa_ia(s, noticias, fg_valor, fg_t, params)
    msg            = mensaje(s, narrativa, noticias, fg_valor, params)

    estado = cargar_estado()
    cambio = (estado.get("dir") != s["dir"] or
              (s["score"] >= params["min_score_envio"] and estado.get("score",0) < params["min_score_envio"]) or
              s["score"] >= 75 or ballena or not estado)

    if cambio:
        print("  Enviando señal a Telegram...")
        await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=msg, parse_mode="Markdown")

        # Guardar en historial para evaluación futura
        historial = cargar_historial()
        historial.append({
            "ts":      datetime.now().isoformat(),
            "precio":  s["precio"],
            "dir":     s["dir"],
            "score":   s["score"],
            "tp1":     s["tp1"],
            "tp2":     s["tp2"],
            "sl":      s["sl"],
            "evaluada":False,
            "resultado": None,
        })
        guardar_historial(historial)

        with open(ESTADO_FILE,"w") as f:
            json.dump({"dir":s["dir"],"score":s["score"],
                       "ts":datetime.now().isoformat(),"ballena":ballena}, f)
        print("  Enviado y registrado en historial.")
    else:
        print(f"  Sin cambios relevantes.")

    # Reporte diario a las 8am
    ahora = datetime.now()
    if ahora.hour == 8 and (not ultimo_reporte or (ahora - ultimo_reporte).days >= 1):
        await reporte_diario(bot, params)
        return True  # señal de que se envió reporte

    return False

async def main():
    print("="*60)
    print("PHANTOM NEXUS v7.0 — Auto-aprendizaje activo")
    print("Evalúa señales cada 8h · Ajusta parámetros solo")
    print("Reporte diario a las 8AM · Ctrl+C para detener")
    print("="*60)

    params        = cargar_params()
    ex_s          = exchange_spot()
    ex_f          = exchange_futures()
    bot           = Bot(token=TELEGRAM_TOKEN)
    ultimo_reporte = None

    reporte = await ciclo(ex_s, ex_f, params, bot, ultimo_reporte)
    if reporte: ultimo_reporte = datetime.now()

    while True:
        await asyncio.sleep(30*60)
        params  = cargar_params()  # recarga por si se ajustaron
        reporte = await ciclo(ex_s, ex_f, params, bot, ultimo_reporte)
        if reporte: ultimo_reporte = datetime.now()

if __name__ == "__main__":
    asyncio.run(main())
