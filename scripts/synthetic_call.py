"""Synthetic inbound call against the live NexaDesk voice line.

Signs a Twilio /voice/inbound webhook, opens the media-stream WebSocket the
TwiML points at, plays caller questions as 8 kHz mu-law (Deepgram TTS), and
transcribes everything the receptionist says back (Deepgram STT).
Usage: python -I synthetic_call.py <nexa_desk .env path>
"""

import asyncio
import base64
import json
import re
import sys
import time
import uuid
import urllib.request
import urllib.parse

ENV = {}
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, _, v = line.partition("=")
        ENV[k.strip()] = v.strip().strip('"').strip("'")

BASE = "https://nexadesk-api-xx1h.onrender.com"
TO = "+17813655768"
FROM = "+15005550006"  # Twilio magic test number, never a real caller
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
DG = ENV.get("TTS_API_KEY") or ENV["STT_API_KEY"]
QUESTIONS = [
    "Hi. Does your receptionist work on WhatsApp?",
    "Okay. And how is it built? What does it run on?",
]


def http(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read()


def tts(text):
    q = urllib.parse.urlencode(
        {"model": "aura-asteria-en", "encoding": "mulaw", "sample_rate": 8000, "container": "none"}
    )
    _, audio = http(
        f"https://api.deepgram.com/v1/speak?{q}",
        json.dumps({"text": text}).encode(),
        {"Authorization": f"Token {DG}", "Content-Type": "application/json"},
    )
    return audio


def stt(audio):
    if not audio:
        return ""
    q = urllib.parse.urlencode({"model": "nova-2", "encoding": "mulaw", "sample_rate": 8000, "punctuate": "true"})
    _, body = http(
        f"https://api.deepgram.com/v1/listen?{q}",
        audio,
        {"Authorization": f"Token {DG}", "Content-Type": "application/octet-stream"},
    )
    return json.loads(body)["results"]["channels"][0]["alternatives"][0]["transcript"]


async def main():
    from twilio.request_validator import RequestValidator
    import websockets

    call_sid = "CA" + uuid.uuid4().hex
    params = {
        "CallSid": call_sid,
        "From": FROM,
        "To": TO,
        "CallStatus": "ringing",
        "Direction": "inbound",
        "AccountSid": ENV["TELEPHONY_ACCOUNT_SID"],
    }
    url = f"{BASE}/voice/inbound"
    sig = RequestValidator(ENV["TELEPHONY_AUTH_TOKEN"]).compute_signature(url, params)
    t0 = time.time()
    status, twiml = http(
        url,
        urllib.parse.urlencode(params).encode(),
        {
            "X-Twilio-Signature": sig,
            "User-Agent": "TwilioProxy/1.1",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    twiml = twiml.decode()
    print(f"inbound webhook: HTTP {status} in {time.time() - t0:.2f}s")
    m = re.search(r'<Stream url="([^"]+)"', twiml)
    if not m:
        print("NO STREAM in TwiML:", twiml)
        return
    ws_url = m.group(1)
    print("stream:", ws_url.split("/voice/")[0], "/voice/stream/...")

    clips = [tts(q) for q in QUESTIONS]
    stream_sid = "MZ" + uuid.uuid4().hex
    silence = bytes([0xFF]) * 160
    received = bytearray()
    last_rx = [0.0]

    async with websockets.connect(ws_url, user_agent_header=UA, open_timeout=20) as ws:

        async def reader():
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("event") == "media":
                        received.extend(base64.b64decode(msg["media"]["payload"]))
                        last_rx[0] = time.time()
            except websockets.ConnectionClosed:
                pass

        rtask = asyncio.create_task(reader())
        await ws.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
        await ws.send(
            json.dumps(
                {
                    "event": "start",
                    "sequenceNumber": "1",
                    "streamSid": stream_sid,
                    "start": {
                        "streamSid": stream_sid,
                        "callSid": call_sid,
                        "accountSid": ENV["TELEPHONY_ACCOUNT_SID"],
                        "tracks": ["inbound"],
                        "customParameters": {"call_sid": call_sid},
                        "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
                    },
                }
            )
        )
        seq = [2]

        async def send(chunk):
            await ws.send(
                json.dumps(
                    {
                        "event": "media",
                        "sequenceNumber": str(seq[0]),
                        "streamSid": stream_sid,
                        "media": {"payload": base64.b64encode(chunk).decode()},
                    }
                )
            )
            seq[0] += 1
            await asyncio.sleep(0.02)

        async def listen(label, start, max_wait=40.0, quiet=6.0):
            mark = len(received)
            first = None
            while time.time() - start < max_wait:
                await send(silence)
                if len(received) > mark and first is None:
                    first = time.time() - start
                if first is not None and time.time() - last_rx[0] > quiet:
                    break
            audio = bytes(received[mark:])
            text = await asyncio.to_thread(stt, audio)
            fa = f"{first:.2f}s" if first is not None else "NO AUDIO"
            print(f"\n[{label}] first audio after {fa}, {len(audio) / 8000:.1f}s of speech")
            print(f"  says: {text!r}")

        await listen("greeting", time.time())
        for q, clip in zip(QUESTIONS, clips, strict=True):
            print(f"\ncaller: {q!r}")
            for i in range(0, len(clip), 160):
                await send(clip[i : i + 160].ljust(160, b"\xff"))
            await listen("reply", time.time())

        await ws.send(json.dumps({"event": "stop", "streamSid": stream_sid, "stop": {"callSid": call_sid}}))
        await asyncio.sleep(1)
        rtask.cancel()

    # Tell the backend the call ended, as Twilio would.
    sp = {"CallSid": call_sid, "CallStatus": "completed", "From": FROM, "To": TO, "CallDuration": "40"}
    surl = f"{BASE}/voice/status"
    ssig = RequestValidator(ENV["TELEPHONY_AUTH_TOKEN"]).compute_signature(surl, sp)
    try:
        st, _ = http(
            surl,
            urllib.parse.urlencode(sp).encode(),
            {
                "X-Twilio-Signature": ssig,
                "User-Agent": "TwilioProxy/1.1",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        print(f"\nstatus callback: HTTP {st}")
    except Exception as e:
        print("\nstatus callback failed:", e)
    print("call_sid:", call_sid)


asyncio.run(main())
