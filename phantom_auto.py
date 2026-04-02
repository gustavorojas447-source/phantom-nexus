"""
PHANTOM NEXUS v6.0 — IA Generativa + Noticias + Sentiment + Multi-TF
El bot más completo que existe para BTC
"""
import ccxt, pandas as pd, ta, asyncio, json, os, urllib.request, ssl, certifi, re
from datetime import datetime
from telegram import Bot

TELEGRAM_TOKEN   = os.environ.get("TELEGRAM_TOKEN","")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID","")
ANTHROPIC_KEY    = os.environ.get("ANTHROPIC_KEY","")  # <- pon tu key aquí
SYMBOL           = "BTC/USDT"
ESTADO_FILE      = "ultimo_estado.json"
FUNDING_EXTREMO  = 0.001
BALLENA_X        = 3.0

# ─────────────────────────────────────────
# EXCHANGES
# ─────────────────────────────────────────
def exchange_spot():
    return ccxt.binance({"enableRateLimit": True})

def exchange_futures():
    return ccxt.binance({"enableRateLimit": True, "options": {"defaultType": "future"}})

# ─────────────────────────────────────────
# DATOS DE MERCADO
# ─────────────────────────────────────────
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

def detectar_ballena(df):
    u = df.iloc[-1]
    ratio = u["vol"] / u["vol_ma"] if u["vol_ma"] > 0 else 1.0
    if ratio >= BALLENA_X:
        return True, round(ratio,1), "compradora" if u["close"]>u["open"] else "vendedora"
    return False, round(ratio,1), "neutro"

def obtener_funding(ex_f):
    try:
        d = ex_f.fetch_funding_rate("BTC/USDT:USDT")
        return float(d.get("fundingRate", 0) or 0)
    except: return 0.0

# ─────────────────────────────────────────
# NOTICIAS CRYPTO EN TIEMPO REAL
# ─────────────────────────────────────────
def obtener_noticias():
    """Obtiene titulares de CoinDesk y CryptoPanic RSS — sin API key"""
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
            # Extrae títulos del XML/RSS
            titulos = re.findall(r"<title><!\[CDATA\[(.*?)\]\]></title>", html)
            if not titulos:
                titulos = re.findall(r"<title>(.*?)</title>", html)
            # Filtra titulares relevantes de Bitcoin
            for t in titulos[1:6]:  # salta el título del feed
                t = t.strip()
                if t and len(t) > 10:
                    noticias.append(t)
            if len(noticias) >= 8:
                break
        except:
            continue

    return noticias[:8] if noticias else ["No se pudieron obtener noticias en este momento"]

# ─────────────────────────────────────────
# FEAR & GREED INDEX
# ─────────────────────────────────────────
def obtener_fear_greed():
    """API pública de Alternative.me — sin key"""
    try:
        ctx  = ssl.create_default_context(cafile=certifi.where())
        resp = urllib.request.urlopen(
            "https://api.alternative.me/fng/?limit=1", context=ctx, timeout=8
        )
        data = json.loads(resp.read())
        valor = int(data["data"][0]["value"])
        texto = data["data"][0]["value_classification"]
        return valor, texto
    except:
        return 50, "Neutral"

# ─────────────────────────────────────────
# SMC
# ─────────────────────────────────────────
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

# ─────────────────────────────────────────
# ANÁLISIS COMPLETO
# ─────────────────────────────────────────
def analizar(df15m, df1h, df4h, df1d, funding, ballena, b_ratio, b_dir):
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

    rsi4h,rsi1d = u4["rsi"],u1d["rsi"]
    if rsi4h<38:
        score+=20; razones.append(f"RSI 4H sobrevendido ({rsi4h:.1f})")
        if dir_=="NEUTRO": dir_="LONG"
        if rsi1d<45: score+=8; razones.append(f"RSI 1D confirma ({rsi1d:.1f})")
    elif rsi4h>62:
        score+=20; razones.append(f"RSI 4H sobrecomprado ({rsi4h:.1f})")
        if dir_=="NEUTRO": dir_="SHORT"
        if rsi1d>55: score+=8; razones.append(f"RSI 1D confirma ({rsi1d:.1f})")
    else: razones.append(f"RSI neutro ({rsi4h:.1f})")

    if ballena:
        score+=20; razones.append(f"BALLENA {b_dir.upper()} — {b_ratio}x volumen")
        if dir_=="NEUTRO": dir_="LONG" if b_dir=="compradora" else "SHORT"

    if funding>FUNDING_EXTREMO:
        score+=10; razones.append(f"Funding alto ({funding*100:.4f}%) — presión SHORT")
        if dir_=="NEUTRO": dir_="SHORT"
    elif funding<-FUNDING_EXTREMO:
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
        sl,tp1,tp2 = precio-atr*1.8, precio+atr*2.2, precio+atr*4.0
    elif dir_=="SHORT":
        if precio<u4["ema21"]:       score+=4; razones.append("Bajo EMA21")
        if u4["ema21"]<u4["ema50"]:  score+=4; razones.append("EMA21<EMA50")
        if precio<u4["ema200"]:      score+=4; razones.append("Bajo EMA200")
        if b1d["bias"]=="BAJISTA":   score+=8; razones.append("Macro 1D bajista")
        sl,tp1,tp2 = precio+atr*1.8, precio-atr*2.2, precio-atr*4.0
    else:
        sl,tp1,tp2 = precio-atr*1.8, precio+atr*2.2, precio+atr*4.0

    score = max(0, min(100, score))
    rr    = round(abs(tp1-precio)/max(abs(precio-sl),1), 1)

    return {
        "ts":datetime.now().strftime("%Y-%m-%d %H:%M"),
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

# ─────────────────────────────────────────
# IA GENERATIVA — Claude con noticias + sentiment
# ─────────────────────────────────────────
def narrativa_ia(s, noticias, fg_valor, fg_texto):
    noticias_txt = "\n".join([f"- {n}" for n in noticias[:6]])

    prompt = f"""Eres un analista experto de Bitcoin con 10 años de experiencia institucional.
Tienes acceso a datos técnicos, on-chain, derivados Y noticias de las últimas horas.
Escribe un análisis narrativo de 4-5 líneas en español, directo y sin rodeos.
Menciona si las noticias apoyan o contradicen la señal técnica.
Sé específico con precios y niveles. Como si le hablaras a un trader profesional.

═══ DATOS TÉCNICOS ═══
Precio BTC: ${s["precio"]:,.2f}
Señal: {s["dir"]} | Score: {s["score"]}/100
RSI 4H: {s["rsi4h"]:.1f} | RSI 1D: {s["rsi1d"]:.1f}
EMA21: ${s["ema21"]:,.0f} | EMA50: ${s["ema50"]:,.0f} | EMA200: ${s["ema200"]:,.0f}
Tendencia macro: {s["macro"]}
Multi-TF: 15m={s["b15"]["bias"]} 1H={s["b1h"]["bias"]} 4H={s["b4h"]["bias"]} 1D={s["b1d"]["bias"]}

═══ DERIVADOS ═══
Funding Rate: {s["funding"]*100:+.4f}%
Ballena: {"SÍ — " + s["b_dir"] + " " + str(s["b_ratio"]) + "x" if s["ballena"] else "No detectada"}

═══ SENTIMENT ═══
Fear & Greed Index: {fg_valor}/100 — {fg_texto}

═══ NOTICIAS ÚLTIMAS HORAS ═══
{noticias_txt}

═══ NIVELES OPERACIONALES ═══
Stop Loss: ${s["sl"]:,.0f} | TP1: ${s["tp1"]:,.0f} | TP2: ${s["tp2"]:,.0f}
Confluencias: {", ".join(s["razones"])}

Responde SOLO el análisis narrativo. Sin títulos, sin bullets. Máximo 5 líneas."""

    try:
        ctx  = ssl.create_default_context(cafile=certifi.where())
        body = json.dumps({
            "model": "claude-sonnet-4-20250514",
            "max_tokens": 400,
            "messages": [{"role": "user", "content": prompt}]
        }).encode()
        req  = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=body,
            headers={
                "Content-Type":      "application/json",
                "anthropic-version": "2023-06-01",
                "x-api-key":         ANTHROPIC_KEY
            }
        )
        resp = urllib.request.urlopen(req, context=ctx, timeout=20)
        data = json.loads(resp.read())
        return data["content"][0]["text"].strip()
    except Exception as e:
        return f"Análisis técnico: {s['dir']} con score {s['score']}/100. {', '.join(s['razones'][:3])}."

# ─────────────────────────────────────────
# FORMATO MENSAJE TELEGRAM
# ─────────────────────────────────────────
def ico_bias(b):
    return "🟢" if b=="ALCISTA" else "🔴" if b=="BAJISTA" else "⚪️"

def fg_emoji(v):
    if v <= 25:   return "😱 Miedo Extremo"
    elif v <= 45: return "😰 Miedo"
    elif v <= 55: return "😐 Neutral"
    elif v <= 75: return "😊 Codicia"
    else:         return "🤑 Codicia Extrema"

def mensaje(s, narrativa, noticias, fg_valor, fg_texto):
    ico    = {"LONG":"🟢","SHORT":"🔴","NEUTRO":"⚪️"}.get(s["dir"],"⚪️")
    fuerza = "FUERTE ⚡️" if s["score"]>=75 else "MODERADA" if s["score"]>=55 else "DÉBIL" if s["score"]>=35 else "SIN SEÑAL"
    alerta = "\n🚨 *SEÑAL DE ALTA CONFIANZA* 🚨" if s["score"]>=75 else ""
    ballena_txt = f"\n🐋 *BALLENA {s['b_dir'].upper()}* — {s['b_ratio']}x" if s["ballena"] else ""
    razones_txt = "\n".join([f"  · {r}" for r in s["razones"]])
    noticias_txt = "\n".join([f"  · {n[:70]}..." if len(n)>70 else f"  · {n}" for n in noticias[:4]])

    return f"""{ico} *PHANTOM NEXUS v6.0 — {s["dir"]} {fuerza}*{alerta}{ballena_txt}
━━━━━━━━━━━━━━━━━━━━
📌 BTC/USDT  💰 *${s["precio"]:,.2f}*  🎯 *{s["score"]}/100*
━━━━━━━━━━━━━━━━━━━━
🤖 *Análisis IA — Noticias + Técnico:*
{narrativa}
━━━━━━━━━━━━━━━━━━━━
📰 *Noticias recientes:*
{noticias_txt}
━━━━━━━━━━━━━━━━━━━━
😱 *Sentiment:* Fear & Greed {fg_valor}/100 — {fg_emoji(fg_valor)}
━━━━━━━━━━━━━━━━━━━━
🕐 *Multi-Timeframe:*
  {ico_bias(s["b15"]["bias"])} 15m RSI:{s["b15"]["rsi"]:.0f} {s["b15"]["bias"]}
  {ico_bias(s["b1h"]["bias"])} 1H  RSI:{s["b1h"]["rsi"]:.0f} {s["b1h"]["bias"]}
  {ico_bias(s["b4h"]["bias"])} 4H  RSI:{s["b4h"]["rsi"]:.0f} {s["b4h"]["bias"]}
  {ico_bias(s["b1d"]["bias"])} 1D  RSI:{s["b1d"]["rsi"]:.0f} {s["b1d"]["bias"]}
━━━━━━━━━━━━━━━━━━━━
📊 *Indicadores:*
  · EMA21: ${s["ema21"]:,.0f} EMA50: ${s["ema50"]:,.0f} EMA200: ${s["ema200"]:,.0f}
  · ATR: ${s["atr"]:,.0f} BB: ${s["bb_low"]:,.0f}–${s["bb_hi"]:,.0f}
  · Funding: {s["funding"]*100:+.4f}% Vol: {s["b_ratio"]}x
━━━━━━━━━━━━━━━━━━━━
🏛 *SMC:*
  · High: ${s["swing_hi"]:,.0f} Low: ${s["swing_lo"]:,.0f}{s["obs_txt"]}
━━━━━━━━━━━━━━━━━━━━
🧠 *Confluencias ({s["score"]}/100):*
{razones_txt}
━━━━━━━━━━━━━━━━━━━━
📐 *Niveles:*
  🛑 SL: ${s["sl"]:,.0f}  ✅ TP1: ${s["tp1"]:,.0f}  🚀 TP2: ${s["tp2"]:,.0f}
  ⚖️ R/R: 1:{s["rr"]}
━━━━━━━━━━━━━━━━━━━━
🕐 {s["ts"]} · Phantom Nexus v6.0"""

# ─────────────────────────────────────────
# CICLO PRINCIPAL
# ─────────────────────────────────────────
def cargar_estado():
    if os.path.exists(ESTADO_FILE):
        with open(ESTADO_FILE) as f: return json.load(f)
    return {}

async def enviar(token, chat_id, msg):
    bot = Bot(token=token)
    await bot.send_message(chat_id=chat_id, text=msg, parse_mode="Markdown")

async def ciclo(ex_s, ex_f):
    print(f"\n[{datetime.now().strftime('%H:%M:%S')}] Analizando...")

    df15m = indicadores(velas(ex_s,"15m",100))
    df1h  = indicadores(velas(ex_s,"1h",200))
    df4h  = indicadores(velas(ex_s,"4h",250))
    df1d  = indicadores(velas(ex_s,"1d",200))
    funding       = obtener_funding(ex_f)
    ballena,br,bd = detectar_ballena(df15m)
    s             = analizar(df15m,df1h,df4h,df1d,funding,ballena,br,bd)

    print(f"  {s['dir']} | Score:{s['score']} | Funding:{s['funding']*100:+.4f}%")
    print("  Obteniendo noticias y Fear & Greed...")
    noticias      = obtener_noticias()
    fg_valor, fg_texto = obtener_fear_greed()
    print(f"  Fear & Greed: {fg_valor} — {fg_texto}")
    print(f"  Noticias: {len(noticias)} obtenidas")

    print("  Generando narrativa con Claude...")
    narrativa = narrativa_ia(s, noticias, fg_valor, fg_texto)
    print(f"  IA: {narrativa[:80]}...")

    msg    = mensaje(s, narrativa, noticias, fg_valor, fg_texto)
    estado = cargar_estado()
    cambio = (estado.get("dir") != s["dir"] or
              (s["score"]>=55 and estado.get("score",0)<55) or
              s["score"]>=75 or ballena or not estado)

    if cambio:
        print("  Enviando a Telegram...")
        await enviar(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, msg)
        with open(ESTADO_FILE,"w") as f:
            json.dump({"dir":s["dir"],"score":s["score"],
                       "ts":datetime.now().isoformat(),"ballena":ballena}, f)
        print("  Enviado.")
    else:
        print(f"  Sin cambios — próximo ciclo en 30 min.")

async def main():
    print("="*60)
    print("PHANTOM NEXUS v6.0 — IA + Noticias + Sentiment + Multi-TF")
    print("El bot de trading más completo para BTC")
    print("Ciclos cada 30 min | Ctrl+C para detener")
    print("="*60)
    ex_s = exchange_spot()
    ex_f = exchange_futures()
    await ciclo(ex_s, ex_f)
    while True:
        await asyncio.sleep(30*60)
        await ciclo(ex_s, ex_f)

if __name__ == "__main__":
    asyncio.run(main())
