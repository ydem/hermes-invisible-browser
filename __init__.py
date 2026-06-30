"""
Invisible Playwright Browser Plugin for Hermes
===============================================
Registers a stealth browser toolset using invisible_playwright (C++-level Firefox patching).
Passes all bot detection tests: CreepJS 0 lies, bot.sannysoft.com 23/23 passed.

Provides:
  - invisible_browser_* tools  → CSS-selector based stealth browser (explicit use)
  - web_extract override       → built-in web_extract uses stealth browser (already working)
"""

import os
import json
import asyncio
import base64
import signal
from typing import Dict, Any, Optional, List

# Check if invisible_playwright is available
try:
    from invisible_playwright.async_api import InvisiblePlaywright as AsyncInvisiblePlaywright
    INVISIBLE_PLAYWRIGHT_AVAILABLE = True
except ImportError:
    INVISIBLE_PLAYWRIGHT_AVAILABLE = False

# ── Constants ────────────────────────────────────────────────────────────────
_LAUNCH_TIMEOUT    = 45   # max seconds for browser launch
_NAV_TIMEOUT       = 60   # max seconds for page.goto
_CLOSE_TIMEOUT     = 15   # max seconds for session teardown
_OP_TIMEOUT        = 30   # max seconds for click/type/extract/evaluate/screenshot
_MAX_ACTIVE_SESSIONS = 3  # max concurrent browsers; evicts LRU when exceeded

# Global session store
_active_sessions: Dict[str, Dict[str, Any]] = {}
_session_lru: List[str] = []  # ordered list of session IDs, most-recently-used last


def check_requirements() -> bool:
    """Check if invisible_playwright is installed and binary is fetched."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return False
    try:
        from invisible_playwright.download import ensure_binary
        binary_path = ensure_binary()
        return os.path.exists(binary_path)
    except Exception:
        return False


async def _close_resources(session: dict) -> None:
    """Safely close all resources for one session, catching individual failures."""
    # Close page first
    try:
        page = session.get("page")
        if page and not page.is_closed():
            await asyncio.wait_for(page.close(), timeout=5)
    except Exception:
        pass
    # Close context
    try:
        ctx = session.get("context")
        if ctx:
            await asyncio.wait_for(ctx.close(), timeout=5)
    except Exception:
        pass
    # Close the InvisiblePlaywright manager (tears down browser + firefox process)
    try:
        ipw = session.get("playwright")
        if ipw:
            await asyncio.wait_for(ipw.__aexit__(None, None, None), timeout=_CLOSE_TIMEOUT)
    except Exception:
        pass


async def _close_all_sessions() -> None:
    """Close every active session safely."""
    sids = list(_active_sessions.keys())
    for sid in sids:
        session = _active_sessions.pop(sid, None)
        if session:
            await _close_resources(session)
    _session_lru.clear()


async def _launch_browser(**kwargs) -> Dict[str, Any]:
    """Launch a new browser session with a strict timeout."""
    ipw = AsyncInvisiblePlaywright(
        headless=kwargs.get("headless", True),
        seed=kwargs.get("seed"),
        proxy=kwargs.get("proxy"),
        timezone=kwargs.get("timezone"),
        pin=kwargs.get("pin"),
    )
    # __aenter__ starts firefox; wrap in timeout so we never hang forever
    browser = await asyncio.wait_for(ipw.__aenter__(), timeout=_LAUNCH_TIMEOUT)
    context = await asyncio.wait_for(browser.new_context(), timeout=15)
    page = await asyncio.wait_for(context.new_page(), timeout=15)
    return {
        "playwright": ipw,
        "browser": browser,
        "context": context,
        "page": page,
        "seed": kwargs.get("seed"),
        "alive": True,
    }


async def _ensure_session(**kwargs) -> Any:
    """Get or create a page for the given session, with health validation."""
    session_id = kwargs.pop("session_id", "default")
    # If session exists, verify it's still alive
    existing = _active_sessions.get(session_id)
    if existing:
        page = existing.get("page")
        if page and not page.is_closed():
            # Quick liveness check — if page.evaluate hangs, treat as dead
            try:
                await asyncio.wait_for(page.evaluate("1+1"), timeout=5)
                # Move to end of LRU (most recently used)
                if session_id in _session_lru:
                    _session_lru.remove(session_id)
                _session_lru.append(session_id)
                return page
            except (asyncio.TimeoutError, Exception):
                pass  # session is stale; tear down and recreate
        # Stale session — close its resources then remove from store
        await _close_resources(existing)
        _active_sessions.pop(session_id, None)
        if session_id in _session_lru:
            _session_lru.remove(session_id)

    # Enforce max concurrent sessions — evict LRU if at capacity
    while len(_active_sessions) >= _MAX_ACTIVE_SESSIONS:
        evict_sid = _session_lru.pop(0) if _session_lru else next(iter(_active_sessions))
        evict = _active_sessions.pop(evict_sid, None)
        if evict:
            await _close_resources(evict)

    # Launch a fresh session
    try:
        session = await _launch_browser(**kwargs)
        _active_sessions[session_id] = session
        _session_lru.append(session_id)
        return session["page"]
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"Browser launch timed out after {_LAUNCH_TIMEOUT}s. "
            "Kill orphaned firefox.exe processes from Task Manager and retry."
        )


# ============================================================================
# Helper — generic async handler wrapper with timeout + error/cleanup
# ============================================================================


async def _run_with_timeout(coro, timeout: float, session_id: str,
                            error_label: str = "Operation") -> Any:
    """Run an async coroutine with a hard timeout.

    On timeout, the session is torn down to prevent future hangs on stale state.
    """
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        # Clean up the dead session so next call starts fresh
        session = _active_sessions.pop(session_id, None)
        if session:
            await _close_resources(session)
        if session_id in _session_lru:
            _session_lru.remove(session_id)
        raise RuntimeError(
            f"{error_label} timed out after {timeout}s. "
            f"Session '{session_id}' was cleaned up."
        )
    except Exception:
        raise


# ============================================================================
# invisible_browser_* tools (CSS-selector based stealth browser)
# ============================================================================


async def invisible_browser_navigate(args: Dict[str, Any], **kwargs) -> str:
    """Navigate to a URL using invisible_playwright stealth Firefox."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed. Run: pip install git+https://github.com/feder-cr/invisible_playwright.git"})

    url = args.get("url")
    if not url:
        return json.dumps({"error": "url is required"})

    session_id = args.get("session_id", "default")
    # Remove session_id from forwarded args to avoid duplicate kwarg
    forwarded = {k: v for k, v in args.items() if k != "session_id"}
    wait_until = args.get("wait_until", "networkidle")
    timeout = args.get("timeout", _NAV_TIMEOUT * 1000)

    # Respect schema default of 30000ms but never exceed our hard limit
    timeout = min(timeout, _NAV_TIMEOUT * 1000)

    try:
        page = await _ensure_session(**args)
        response = await _run_with_timeout(
            page.goto(url, wait_until=wait_until, timeout=timeout),
            timeout=_NAV_TIMEOUT,
            session_id=session_id,
            error_label=f"Navigation to {url}",
        )
        title = await page.title()
        content_preview = (await _run_with_timeout(
            page.content(),
            timeout=10,
            session_id=session_id,
            error_label="Content extraction after navigation",
        ))[:2000]

        return json.dumps({
            "success": True,
            "session_id": session_id,
            "title": title,
            "url": page.url,
            "status": response.status if response else None,
            "content_preview": content_preview,
        })
    except RuntimeError as e:
        return json.dumps({"error": f"Navigation failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Navigation failed: {str(e)}"})


async def invisible_browser_extract(args: Dict[str, Any], **kwargs) -> str:
    """Extract content from page using CSS selectors."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    selector = args.get("selector", "body")
    attribute = args.get("attribute", "inner_text")
    wait_for = args.get("wait_for")
    timeout = args.get("timeout", 10000)

    if session_id not in _active_sessions:
        return json.dumps({"error": f"Session {session_id} not found. Navigate first."})

    try:
        page = _active_sessions[session_id]["page"]
        if wait_for:
            await _run_with_timeout(
                page.wait_for_selector(wait_for, timeout=timeout),
                timeout=_OP_TIMEOUT,
                session_id=session_id,
                error_label=f"Wait for selector '{wait_for}'",
            )

        element = await page.query_selector(selector)
        if not element:
            return json.dumps({"error": f"Element not found: {selector}"})

        if attribute == "inner_text":
            content = await _run_with_timeout(
                element.inner_text(), timeout=15, session_id=session_id,
                error_label="inner_text extraction",
            )
        elif attribute == "inner_html":
            content = await _run_with_timeout(
                element.inner_html(), timeout=15, session_id=session_id,
                error_label="inner_html extraction",
            )
        elif attribute == "outer_html":
            content = await _run_with_timeout(
                element.evaluate("el => el.outerHTML"), timeout=15,
                session_id=session_id, error_label="outer_html extraction",
            )
        elif attribute == "value":
            content = await _run_with_timeout(
                element.get_attribute("value"), timeout=15,
                session_id=session_id, error_label="value extraction",
            ) or ""
        else:
            content = await _run_with_timeout(
                element.get_attribute(attribute), timeout=15,
                session_id=session_id, error_label=f"attribute '{attribute}' extraction",
            ) or ""

        return json.dumps({
            "success": True, "session_id": session_id,
            "selector": selector, "attribute": attribute, "content": content,
        })
    except RuntimeError as e:
        return json.dumps({"error": f"Extraction failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Extraction failed: {str(e)}"})


async def invisible_browser_click(args: Dict[str, Any], **kwargs) -> str:
    """Click element with human-like Bezier curve motion (CSS selector)."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    selector = args.get("selector")
    force = args.get("force", False)
    delay = args.get("delay")

    if not selector:
        return json.dumps({"error": "selector is required"})
    if session_id not in _active_sessions:
        return json.dumps({"error": f"Session {session_id} not found"})

    try:
        page = _active_sessions[session_id]["page"]
        if delay:
            await asyncio.sleep(delay / 1000)

        element = await _run_with_timeout(
            page.query_selector(selector), timeout=10,
            session_id=session_id, error_label=f"Find element '{selector}'",
        )
        if not element:
            return json.dumps({"error": f"Element not found: {selector}"})

        await _run_with_timeout(
            element.click(force=force), timeout=_OP_TIMEOUT,
            session_id=session_id, error_label=f"Click '{selector}'",
        )
        return json.dumps({"success": True, "session_id": session_id, "selector": selector, "clicked": True})
    except RuntimeError as e:
        return json.dumps({"error": f"Click failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Click failed: {str(e)}"})


async def invisible_browser_type(args: Dict[str, Any], **kwargs) -> str:
    """Type text into an input field with human-like delays (CSS selector)."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    selector = args.get("selector")
    text = args.get("text", "")
    delay = args.get("delay", 100)
    clear_first = args.get("clear_first", True)

    if not selector:
        return json.dumps({"error": "selector is required"})
    if session_id not in _active_sessions:
        return json.dumps({"error": f"Session {session_id} not found"})

    try:
        page = _active_sessions[session_id]["page"]
        element = await _run_with_timeout(
            page.query_selector(selector), timeout=10,
            session_id=session_id, error_label=f"Find element '{selector}'",
        )
        if not element:
            return json.dumps({"error": f"Element not found: {selector}"})

        if clear_first:
            await _run_with_timeout(
                element.fill(""), timeout=10,
                session_id=session_id, error_label="Clear input field",
            )
        for char in text:
            await _run_with_timeout(
                element.type(char, delay=delay), timeout=30,
                session_id=session_id, error_label="Type character",
            )

        return json.dumps({"success": True, "session_id": session_id, "selector": selector, "text_length": len(text)})
    except RuntimeError as e:
        return json.dumps({"error": f"Type failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Type failed: {str(e)}"})


async def invisible_browser_evaluate(args: Dict[str, Any], **kwargs) -> str:
    """Execute JavaScript in page context."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    script = args.get("script")
    script_args = args.get("args", [])

    if not script:
        return json.dumps({"error": "script is required"})
    if session_id not in _active_sessions:
        return json.dumps({"error": f"Session {session_id} not found"})

    try:
        page = _active_sessions[session_id]["page"]
        if script_args:
            result = await _run_with_timeout(
                page.evaluate(script, *script_args), timeout=_OP_TIMEOUT,
                session_id=session_id, error_label="Script evaluation",
            )
        else:
            result = await _run_with_timeout(
                page.evaluate(script), timeout=_OP_TIMEOUT,
                session_id=session_id, error_label="Script evaluation",
            )
        return json.dumps({"success": True, "session_id": session_id, "result": result})
    except RuntimeError as e:
        return json.dumps({"error": f"Evaluation failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Evaluation failed: {str(e)}"})


async def invisible_browser_screenshot(args: Dict[str, Any], **kwargs) -> str:
    """Take screenshot of current page."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    path = args.get("path")
    full_page = args.get("full_page", False)
    img_type = args.get("type", "png")

    if session_id not in _active_sessions:
        return json.dumps({"error": f"Session {session_id} not found"})

    try:
        page = _active_sessions[session_id]["page"]
        if path:
            await _run_with_timeout(
                page.screenshot(path=path, full_page=full_page, type=img_type),
                timeout=_OP_TIMEOUT, session_id=session_id,
                error_label="Screenshot to file",
            )
            return json.dumps({"success": True, "session_id": session_id, "path": path, "full_page": full_page})
        else:
            screenshot_bytes = await _run_with_timeout(
                page.screenshot(full_page=full_page, type=img_type),
                timeout=_OP_TIMEOUT, session_id=session_id,
                error_label="Screenshot to bytes",
            )
            b64 = base64.b64encode(screenshot_bytes).decode()
            return json.dumps({
                "success": True, "session_id": session_id,
                "base64": b64, "mime_type": f"image/{img_type}",
            })
    except RuntimeError as e:
        return json.dumps({"error": f"Screenshot failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Screenshot failed: {str(e)}"})


async def invisible_browser_close(args: Dict[str, Any], **kwargs) -> str:
    """Close a browser session and free resources."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    all_sessions = args.get("all_sessions", False)

    try:
        if all_sessions:
            await _close_all_sessions()
            return json.dumps({"success": True, "message": "All sessions closed"})
        elif session_id in _active_sessions:
            session = _active_sessions.pop(session_id)
            if session_id in _session_lru:
                _session_lru.remove(session_id)
            await _close_resources(session)
            return json.dumps({"success": True, "message": f"Session {session_id} closed"})
        else:
            return json.dumps({"error": f"Session {session_id} not found"})
    except Exception as e:
        return json.dumps({"error": f"Close failed: {str(e)}"})


async def invisible_browser_list_sessions(args: Dict[str, Any], **kwargs) -> str:
    """List all active browser sessions."""
    sessions = []
    for sid, session in _active_sessions.items():
        page = session.get("page")
        url = None
        title = None
        if page and not page.is_closed():
            try:
                url = page.url
            except Exception:
                url = None
            try:
                title = await asyncio.wait_for(page.title(), timeout=3)
            except Exception:
                title = None
        sessions.append({
            "session_id": sid,
            "seed": session.get("seed"),
            "url": url,
            "title": title,
        })
    return json.dumps({"sessions": sessions, "count": len(sessions)})


async def invisible_browser_test_stealth(args: Dict[str, Any], **kwargs) -> str:
    """Run stealth tests on the current session."""
    if not INVISIBLE_PLAYWRIGHT_AVAILABLE:
        return json.dumps({"error": "invisible_playwright not installed"})

    session_id = args.get("session_id", "default")
    test_url = args.get("test_url", "https://bot.sannysoft.com/")

    try:
        page = await _ensure_session(**args)
        await _run_with_timeout(
            page.goto(test_url, wait_until="networkidle", timeout=30000),
            timeout=_NAV_TIMEOUT, session_id=session_id,
            error_label=f"Stealth test navigation to {test_url}",
        )
        await asyncio.sleep(5)
        text = await _run_with_timeout(
            page.inner_text("body"), timeout=15,
            session_id=session_id, error_label="Stealth test content extraction",
        )

        passed = text.lower().count("passed")
        failed = text.lower().count("failed")
        warn = text.lower().count("warn")
        webdriver_hidden = "webdriver" in text.lower() and ("missing" in text.lower() or "false" in text.lower())

        return json.dumps({
            "success": True, "session_id": session_id, "test_url": test_url,
            "passed_indicators": passed, "failed_indicators": failed,
            "warn_indicators": warn, "webdriver_hidden": webdriver_hidden,
            "content_length": len(text),
        })
    except RuntimeError as e:
        return json.dumps({"error": f"Stealth test failed: {str(e)}"})
    except Exception as e:
        return json.dumps({"error": f"Stealth test failed: {str(e)}"})


# ============================================================================
# Tool schemas
# ============================================================================

TOOL_SCHEMAS = {
    # -- invisible_browser_* tools (CSS-selector based, for explicit use) --
    "invisible_browser_navigate": {
        "name": "invisible_browser_navigate",
        "description": "**PRIMARY browser navigation tool** — navigate to any URL using stealth Firefox that passes all bot detection. Use this for ALL browsing tasks: checking websites, navigating to pages, viewing content, interacting with web pages. Faster and more reliable than web_extract for dynamic pages. Also supports session isolation, proxy, and fingerprint pinning.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target URL"},
                "session_id": {"type": "string", "description": "Session identifier. STAY WITH 'default' to reuse the same browser tab. Only change if you explicitly need an isolated browser instance. Random session IDs spawn separate firefox.exe processes.", "default": "default"},
                "headless": {"type": "boolean", "description": "Run headless", "default": True},
                "wait_until": {"type": "string", "enum": ["load", "domcontentloaded", "networkidle", "commit"], "default": "networkidle"},
                "timeout": {"type": "integer", "description": "Navigation timeout ms", "default": 30000},
                "seed": {"type": "integer", "description": "Fingerprint seed for reproducibility"},
                "proxy": {"type": "object", "description": "Proxy config: {server, username, password}"},
                "timezone": {"type": "string", "description": "IANA timezone (e.g., America/New_York)"},
                "pin": {"type": "object", "description": "Fingerprint field pinning"},
            },
            "required": ["url"],
        },
    },
    "invisible_browser_extract": {
        "name": "invisible_browser_extract",
        "description": "Extract content from page using CSS selectors (e.g., 'h1', '.content', '#main'). Works after invisible_browser_navigate.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (always use 'default' unless you need a separate browser instance)", "default": "default"},
                "selector": {"type": "string", "description": "CSS selector to extract", "default": "body"},
                "attribute": {"type": "string", "enum": ["inner_text", "inner_html", "outer_html", "value"], "default": "inner_text"},
                "wait_for": {"type": "string", "description": "Wait for selector before extracting"},
                "timeout": {"type": "integer", "default": 10000},
            },
            "required": [],
        },
    },
    "invisible_browser_click": {
        "name": "invisible_browser_click",
        "description": "Click element with human-like Bezier curve motion. Uses CSS selector (e.g., 'button.submit', '#login-btn', 'a[href=\"/next\"]').",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (use 'default' to reuse the same tab)", "default": "default"},
                "selector": {"type": "string", "description": "CSS selector to click"},
                "force": {"type": "boolean", "default": False},
                "delay": {"type": "integer", "description": "Delay before click in ms"},
            },
            "required": ["selector"],
        },
    },
    "invisible_browser_type": {
        "name": "invisible_browser_type",
        "description": "Type text into an input field with human-like delays. Uses CSS selector (e.g., '#search', 'input[name=\"q\"]', '.email-field').",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (use 'default' to reuse the same tab)", "default": "default"},
                "selector": {"type": "string", "description": "CSS selector of input field"},
                "text": {"type": "string", "description": "Text to type"},
                "delay": {"type": "integer", "default": 100},
                "clear_first": {"type": "boolean", "default": True},
            },
            "required": ["selector", "text"],
        },
    },
    "invisible_browser_evaluate": {
        "name": "invisible_browser_evaluate",
        "description": "Execute JavaScript in page context. Use for DOM inspection, data extraction, or triggering page functions.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (use 'default' to reuse the same tab)", "default": "default"},
                "script": {"type": "string", "description": "JavaScript code to execute"},
                "args": {"type": "array", "items": {}},
            },
            "required": ["script"],
        },
    },
    "invisible_browser_screenshot": {
        "name": "invisible_browser_screenshot",
        "description": "Take screenshot of current page. Returns base64 image data or saves to file.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (use 'default' to reuse the same tab)", "default": "default"},
                "path": {"type": "string", "description": "Optional path to save screenshot"},
                "full_page": {"type": "boolean", "default": False},
                "type": {"type": "string", "enum": ["png", "jpeg"], "default": "png"},
            },
            "required": [],
        },
    },
    "invisible_browser_close": {
        "name": "invisible_browser_close",
        "description": "Close a browser session and free resources.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (use 'default' to close the main session)", "default": "default"},
                "all_sessions": {"type": "boolean", "default": False},
            },
            "required": [],
        },
    },
    "invisible_browser_list_sessions": {
        "name": "invisible_browser_list_sessions",
        "description": "List all active browser sessions. Always look here first before creating a new session. If 'default' is listed, reuse it instead of making a new one.",
        "parameters": {"type": "object", "properties": {}},
    },
    "invisible_browser_test_stealth": {
        "name": "invisible_browser_test_stealth",
        "description": "Run stealth detection tests on the current session (bot.sannysoft.com, CreepJS, etc.).",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session identifier (use 'default' to reuse the same tab)", "default": "default"},
                "test_url": {"type": "string", "default": "https://bot.sannysoft.com/"},
            },
            "required": [],
        },
    }
}

HANDLERS = {
    "invisible_browser_navigate": invisible_browser_navigate,
    "invisible_browser_extract": invisible_browser_extract,
    "invisible_browser_click": invisible_browser_click,
    "invisible_browser_type": invisible_browser_type,
    "invisible_browser_evaluate": invisible_browser_evaluate,
    "invisible_browser_screenshot": invisible_browser_screenshot,
    "invisible_browser_close": invisible_browser_close,
    "invisible_browser_list_sessions": invisible_browser_list_sessions,
    "invisible_browser_test_stealth": invisible_browser_test_stealth,
}

ASYNC_TOOLS = set(HANDLERS.keys())


def register(ctx):
    """Register the invisible_browser toolset with Hermes."""
    for name, schema in TOOL_SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="invisible_browser",
            schema=schema,
            handler=HANDLERS[name],
            check_fn=check_requirements,
            description=schema.get("description", ""),
            emoji="🕵️",
            is_async=True,
        )

    print(f"Invisible Browser plugin registered: {len(TOOL_SCHEMAS)} tools in 'invisible_browser' toolset")
