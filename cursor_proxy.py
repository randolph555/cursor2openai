#!/usr/bin/env python3
"""Cursor API Proxy - 修复版：确保页面完全初始化"""

import json
import time
import uuid
import asyncio
import os
from pathlib import Path
from typing import List, Optional
from datetime import datetime

from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from playwright.async_api import async_playwright

CURSOR_URL = "https://www.cursor.com/zh/learn"
USER_DATA_DIR = Path.home() / ".cursor_proxy" / "browser_session"
DEFAULT_MODEL = "anthropic/claude-sonnet-4.5"
AVAILABLE_MODELS = [
    "gpt-5", "claude-opus-4-1-20250805", "claude-opus-4-20250514",
    "claude-sonnet-4-20250514", "anthropic/claude-sonnet-4.5", "gemini-2.5-pro", 
    "google/gemini-2.5-flash", "deepseek-v3.1"
]

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

class MessagePart(BaseModel):
    type: str
    text: Optional[str] = None
    image_url: Optional[dict] = None
    image: Optional[str] = None  # 支持直接的 image 字段

class Message(BaseModel):
    role: str
    content: str | List[MessagePart]

class ChatRequest(BaseModel):
    model: str = DEFAULT_MODEL
    messages: List[Message]
    stream: bool = False
    tools: Optional[List[dict]] = None  # 支持 function calling

def verify_OPENAI_API_KEY(authorization: Optional[str] = Header(None)):
    if not OPENAI_API_KEY:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization")
    if authorization[7:] != OPENAI_API_KEY:
        raise HTTPException(401, "Invalid API key")

class BrowserManager:
    def __init__(self):
        self.playwright = None
        self.context = None
        self.page = None
        self.last_check = None
        self.is_ready = False
    
    async def start(self):
        USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.playwright = await async_playwright().start()
        
        is_headless = os.getenv("HEADLESS", "false").lower() == "true"
        
        self.context = await self.playwright.chromium.launch_persistent_context(
            user_data_dir=str(USER_DATA_DIR),
            headless=is_headless,
            args=['--disable-blink-features=AutomationControlled', '--no-sandbox', '--disable-dev-shm-usage'],
            viewport={'width': 1920, 'height': 1080},
            user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'
        )
        
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        
        await self.page.goto(CURSOR_URL, wait_until='networkidle', timeout=90000)
        
        # 关键：等待页面初始化并验证接口可用
        print("⏳ 等待页面初始化...")
        for attempt in range(10):
            await asyncio.sleep(3)
            
            test_result = await self.page.evaluate("""
                async (model) => {
                    try {
                        const resp = await fetch('/api/chat', {
                            method: 'POST',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({
                                model: model,
                                id: 'test',
                                messages: [{role: 'user', parts: [{type: 'text', text: 'hi'}]}],
                                trigger: 'submit-message'
                            })
                        });
                        return {status: resp.status, ok: resp.ok};
                    } catch (err) {
                        return {error: err.toString()};
                    }
                }
            """, DEFAULT_MODEL)
            
            if test_result.get('status') == 200 or test_result.get('ok'):
                self.is_ready = True
                print(f"✅ 页面初始化完成 (尝试 {attempt + 1}/10)")
                break
            
            if attempt < 9:
                print(f"⏳ 接口未就绪 (尝试 {attempt + 1}/10)，继续等待...")
        
        if not self.is_ready:
            print("⚠️ 页面可能未完全初始化，但将继续运行")
        
        cookies = await self.context.cookies()
        print(f"🍪 获取到 {len(cookies)} 个 cookies")
    
    async def ensure_ready(self):
        if not self.last_check or (datetime.now() - self.last_check).total_seconds() > 120:
            if not self.page.url.startswith(CURSOR_URL):
                await self.page.goto(CURSOR_URL, wait_until='domcontentloaded', timeout=60000)
                await asyncio.sleep(2)
            self.last_check = datetime.now()
    
    async def stream_fetch(self, data: dict):
        await self.ensure_ready()
        
        stream_id = f"stream_{uuid.uuid4().hex[:8]}"
        queue = asyncio.Queue()
        
        await self.page.expose_function(f"_chunk_{stream_id}", lambda chunk: asyncio.create_task(queue.put(chunk)))
        await self.page.expose_function(f"_done_{stream_id}", lambda: asyncio.create_task(queue.put(None)))
        await self.page.expose_function(f"_error_{stream_id}", lambda err: asyncio.create_task(queue.put({"error": err})))
        
        asyncio.create_task(self.page.evaluate(f"""
            async (data) => {{
                try {{
                    const resp = await fetch('/api/chat', {{
                        method: 'POST',
                        headers: {{'Content-Type': 'application/json'}},
                        body: JSON.stringify(data)
                    }});
                    
                    if (!resp.ok) {{
                        window._error_{stream_id}(`HTTP ${{resp.status}}: ${{await resp.text()}}`);
                        return;
                    }}
                    
                    const reader = resp.body.getReader();
                    const decoder = new TextDecoder();
                    let buffer = '';
                    
                    while (true) {{
                        const {{done, value}} = await reader.read();
                        if (done) break;
                        
                        buffer += decoder.decode(value, {{stream: true}});
                        const lines = buffer.split('\\n');
                        buffer = lines.pop();
                        
                        for (const line of lines) {{
                            if (line.trim()) {{
                                window._chunk_{stream_id}(line);
                            }}
                        }}
                    }}
                    
                    if (buffer.trim()) {{
                        window._chunk_{stream_id}(buffer);
                    }}
                    
                    window._done_{stream_id}();
                }} catch (err) {{
                    window._error_{stream_id}(err.toString());
                }}
            }}
        """, data))
        
        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            if isinstance(chunk, dict) and 'error' in chunk:
                raise Exception(chunk['error'])
            yield chunk
    
    async def close(self):
        if self.context:
            await self.context.close()
        if self.playwright:
            await self.playwright.stop()

browser = None

def to_cursor_format(messages: List[Message], model: str, tools: Optional[List[dict]] = None) -> dict:
    cursor_messages = []
    for m in messages:
        if isinstance(m.content, str):
            # 纯文本消息
            cursor_messages.append({
                "role": m.role,
                "parts": [{"type": "text", "text": m.content}]
            })
        else:
            # 多部分消息（文本+图片）
            parts = []
            for part in m.content:
                if part.type == "text":
                    parts.append({"type": "text", "text": part.text})
                elif part.type == "image_url" and part.image_url:
                    # 转换 OpenAI 格式的图片为 Cursor 格式
                    image_data = part.image_url.get("url", "")
                    parts.append({"type": "image", "image": image_data})
                elif part.type == "image" and part.image:
                    # 直接的 image 格式
                    parts.append({"type": "image", "image": part.image})
            cursor_messages.append({
                "role": m.role,
                "parts": parts
            })
    
    result = {
        "model": model,
        "id": f"req_{uuid.uuid4().hex[:16]}",
        "messages": cursor_messages,
        "trigger": "submit-message",
        "__rid": f"RID_{uuid.uuid4().hex}"
    }
    
    # 如果有 tools，添加到请求中
    if tools:
        result["tools"] = tools
    
    # 调试日志：打印发送的数据（截断图片数据）
    import copy
    debug_result = copy.deepcopy(result)
    for msg in debug_result.get("messages", []):
        for part in msg.get("parts", []):
            if part.get("type") == "image" and part.get("image"):
                part["image"] = part["image"][:50] + "..." if len(part["image"]) > 50 else part["image"]
    print(f"🔍 发送给 Cursor 的数据: {json.dumps(debug_result, ensure_ascii=False, indent=2)}")
    
    return result

def parse_sse(text: str) -> tuple:
    content = ""
    usage = {}
    for line in text.split('\n'):
        if line.startswith('data: '):
            try:
                event = json.loads(line[6:])
                if event.get('type') == 'text-delta':
                    content += event.get('delta', '')
                if 'messageMetadata' in event and 'usage' in event['messageMetadata']:
                    u = event['messageMetadata']['usage']
                    usage = {
                        "prompt_tokens": u.get('inputTokens', 0),
                        "completion_tokens": u.get('outputTokens', 0),
                        "total_tokens": u.get('totalTokens', 0)
                    }
            except:
                pass
    return content, usage

app = FastAPI(title="Cursor API Proxy - Fixed")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, 
                  allow_methods=["*"], allow_headers=["*"])

@app.on_event("startup")
async def startup():
    global browser
    browser = BrowserManager()
    await browser.start()

@app.on_event("shutdown")
async def shutdown():
    if browser:
        await browser.close()

@app.get("/health")
async def health():
    return {"status": "ok", "ready": browser.is_ready if browser else False}

@app.post("/v1/chat/completions")
async def chat(req: ChatRequest, authorization: Optional[str] = Header(None)):
    verify_OPENAI_API_KEY(authorization)
    
    if req.model not in AVAILABLE_MODELS:
        raise HTTPException(400, f"不支持的模型: {req.model}")
    
    cursor_req = to_cursor_format(req.messages, req.model, req.tools)
    
    if req.stream:
        async def generate():
            try:
                async for line in browser.stream_fetch(cursor_req):
                    if line.startswith('data: '):
                        data_str = line[6:].strip()
                        if data_str == '[DONE]':
                            yield "data: [DONE]\n\n"
                            return
                        
                        try:
                            event = json.loads(data_str)
                            if event.get('type') == 'text-delta' and 'delta' in event:
                                chunk = {
                                    "id": cursor_req["id"],
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": req.model,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"role": "assistant", "content": event['delta']},
                                        "finish_reason": None
                                    }]
                                }
                                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                            
                            elif event.get('type') == 'text-end':
                                final = {
                                    "id": cursor_req["id"],
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": req.model,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {},
                                        "finish_reason": "stop"
                                    }]
                                }
                                yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
                                yield "data: [DONE]\n\n"
                                return
                        except json.JSONDecodeError:
                            pass
            except Exception as e:
                raise HTTPException(500, str(e))
        
        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
        )
    
    result = await browser.page.evaluate("""
        async (data) => {
            try {
                const resp = await fetch('/api/chat', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(data)
                });
                return {status: resp.status, text: await resp.text()};
            } catch (err) {
                return {status: 0, text: '', error: err.toString()};
            }
        }
    """, cursor_req)
    
    if result.get('error') or result['status'] != 200:
        raise HTTPException(result.get('status', 500), result.get('text', result.get('error', 'Unknown error')))
    
    content, usage = parse_sse(result['text'])
    return {
        "id": cursor_req["id"],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop"
        }],
        "usage": usage
    }

@app.get("/v1/models")
async def models():
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "created": int(time.time()), "owned_by": "cursor"} 
                 for m in AVAILABLE_MODELS]
    }

if __name__ == "__main__":
    import uvicorn
    print("🚀 Cursor API Proxy - Fixed Version")
    print(f"📁 {USER_DATA_DIR}")
    uvicorn.run(app, host="0.0.0.0", port=8888)
