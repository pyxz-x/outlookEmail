from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
import urllib.parse
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from flask import stream_with_context

if TYPE_CHECKING:
    from web_outlook_app import *  # noqa: F403


# ==================== Graph OAuth 自动提取 ====================

# client_id 和 redirect_uri 复用 01_bootstrap.py 中的 OAUTH_CLIENT_ID / OAUTH_REDIRECT_URI，
# 不再单独定义 GRAPH_EXTRACT_CLIENT_ID / GRAPH_EXTRACT_REDIRECT_URI 环境变量。
# scope 和 authority 为 Graph 自动提取专用，值与常规 OAuth 不同，保持独立。
GRAPH_EXTRACT_SCOPE = os.getenv(
    "GRAPH_EXTRACT_SCOPE",
    "offline_access https://outlook.office.com/IMAP.AccessAsUser.All",
)
# GraphAPI：与 OAUTH_GRAPH_SCOPES 对齐，含读信 / 邮件管理和发信权限 / User.Read
GRAPH_EXTRACT_GRAPH_SCOPE = os.getenv(
    "GRAPH_EXTRACT_GRAPH_SCOPE",
    " ".join(["offline_access", *OAUTH_GRAPH_SCOPES]),
)
GRAPH_EXTRACT_AUTHORITY = os.getenv("GRAPH_EXTRACT_AUTHORITY", "consumers")
GRAPH_EXTRACT_SCOPE_BY_MODE = {
    "imap": GRAPH_EXTRACT_SCOPE,
    "graph": GRAPH_EXTRACT_GRAPH_SCOPE,
}

# 「自动授权」（browser 引擎）固定使用 GraphAPI：common 权威 + Graph scope + state=12345，
# 与「🔑 手动 Graph 授权并保存 Outlook 账号」生成的链接一致，便于用户对照排查。
AUTO_AUTH_AUTHORITY = os.getenv("OUTLOOK_AUTO_AUTH_AUTHORITY", "common")
AUTO_AUTH_STATE = os.getenv("OUTLOOK_AUTO_AUTH_STATE", "12345")
# 设置项：自动授权使用的浏览器可执行文件路径（留空则自动查找 Chrome/Edge）
AUTO_AUTH_BROWSER_PATH_SETTING = "outlook_auto_auth_browser_path"

# Backward-compatible aliases for existing docs/tests.
GRAPH_CLIENT_ID = OAUTH_CLIENT_ID
GRAPH_REDIRECT_URI = OAUTH_REDIRECT_URI
GRAPH_SCOPE = GRAPH_EXTRACT_SCOPE

GRAPH_OAUTH_TASKS: Dict[str, Dict[str, Any]] = {}
GRAPH_OAUTH_DONE = object()


def normalize_graph_oauth_mode(mode: Any) -> str:
    normalized = str(mode or "graph").strip().lower()
    return normalized if normalized in GRAPH_EXTRACT_SCOPE_BY_MODE else "graph"


GRAPH_OAUTH_ENGINES = ("http", "browser")


def normalize_graph_oauth_engine(engine: Any) -> str:
    """http=纯 HTTP 模拟登录（默认）；browser=本机浏览器自动填写账号密码。"""
    normalized = str(engine or "http").strip().lower()
    return normalized if normalized in GRAPH_OAUTH_ENGINES else "http"


def graph_oauth_mode_label(mode: str) -> str:
    return "GraphAPI" if mode == "graph" else "IMAP授权"


def graph_oauth_sse(payload: Dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def graph_oauth_safe_details(details: Any) -> str:
    return sanitize_error_details(str(details or ""))[:500]


def graph_oauth_log(log: Optional[Callable[[str], None]], message: str) -> None:
    if log:
        log(graph_oauth_safe_details(message))


def make_graph_oauth_response(success: bool, error: str = "", details: str = "",
                              **extra: Any) -> Dict[str, Any]:
    payload = {"success": bool(success)}
    if error:
        payload["error"] = graph_oauth_safe_details(error)
    if details:
        payload["details"] = graph_oauth_safe_details(details)
    payload.update(extra)
    return payload


def build_graph_authorize_url(client_id: str, redirect_uri: str, scope: str,
                              authority: str, state: str = AUTO_AUTH_STATE) -> str:
    """构造 Microsoft 授权链接。

    参数顺序与编码方式与「🔑 手动 Graph 授权并保存 Outlook 账号」生成的链接保持一致
    （scope 用 `+` 分隔、`/` 编码为 %2F），便于用户对照排查。
    """
    url = (
        f"https://login.microsoftonline.com/{authority}/oauth2/v2.0/authorize"
        f"?client_id={urllib.parse.quote(client_id, safe='')}"
        f"&response_type=code"
        f"&redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"
        f"&response_mode=query"
        f"&scope={urllib.parse.quote_plus(scope)}"
    )
    if state:
        url += f"&state={urllib.parse.quote(state, safe='')}"
    return url


def make_light_response(url: str, text: str = "", status_code: int = 200):
    return type("GraphOauthResponse", (), {
        "url": url,
        "text": text,
        "status_code": status_code,
        "headers": {},
    })()


def extract_hidden_inputs(html: str) -> Dict[str, str]:
    return {
        name: value
        for name, value in re.findall(
            r'<input[^>]*name="([^"]*)"[^>]*value="([^"]*)"',
            html or "",
            re.IGNORECASE,
        )
    }


def absolute_form_action(action: str, current_url: str) -> str:
    action = (action or "").replace("&amp;", "&")
    if action.startswith("http"):
        return action
    base = urllib.parse.urlparse(current_url)
    if action.startswith("/"):
        return f"{base.scheme}://{base.netloc}{action}"
    path = urllib.parse.urljoin(f"{base.scheme}://{base.netloc}{base.path}", action)
    return path


_PIPL_CONSENT_API = "https://account.live.com/API/ChinaPIPLAccrual"


def _decode_embedded_js_string(raw: str) -> str:
    """还原页面内联 JSON 中被转义成 \\u002f 等形式的字符串。"""
    if not raw:
        return ""
    try:
        return json.loads(f'"{raw}"')
    except Exception:
        return (
            raw.replace("\\u002f", "/")
            .replace("\\u002F", "/")
            .replace("\\u003a", ":")
            .replace("\\u0026", "&")
            .replace("\\u003d", "=")
        )


def accept_china_pipl_consent(
    session: Any,
    page_url: str,
    page_html: str,
    *,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """处理 Microsoft 中国大陆账号的 PIPL（个人信息跨境）同意中断页。

    该中断页没有普通 <form>，前端脚本会携带页面配置（uaid / scid / hpgid）
    调用 API/ChinaPIPLAccrual 记录同意结果，然后跳转到
    $Config.WLXAccount.chinaPIPLAccrual.successUrl 继续 OAuth 授权码流程。
    """
    html_text = page_html or ""
    success_match = re.search(r'"successUrl"\s*:\s*"([^"]+)"', html_text)
    if not success_match:
        return {"ok": False, "detail": "PIPL 页面缺少 successUrl"}
    success_url = _decode_embedded_js_string(success_match.group(1).strip())

    def pick(pattern: str, default: str = "") -> str:
        found = re.search(pattern, html_text)
        return found.group(1).strip() if found else default

    uaid = pick(r'"uaid"\s*:\s*"([0-9a-fA-F]+)"')
    scid = pick(r'"scid"\s*:\s*(\d+)')
    hpgid = pick(r'Account_ChinaPIPLAccrualInterruptPage_Client"\s*:\s*(\d+)') or pick(
        r'"piplConsent"\s*:\s*(\d+)'
    ) or pick(r'"hpgid"\s*:\s*(\d+)')
    uiflvr = pick(r'"uiflvr"\s*:\s*(\d+)', "1")
    eipt = _decode_embedded_js_string(pick(r'"eipt"\s*:\s*"((?:[^"\\]|\\.)*)"'))
    tcxt = _decode_embedded_js_string(pick(r'"tcxt"\s*:\s*"((?:[^"\\]|\\.)*)"'))
    canary = _decode_embedded_js_string(pick(r'"apiCanary"\s*:\s*"((?:[^"\\]|\\.)*)"'))

    if not (uaid and scid and hpgid):
        return {
            "ok": False,
            "detail": f"PIPL 页面配置不完整 (uaid={bool(uaid)}, scid={bool(scid)}, hpgid={bool(hpgid)})",
        }

    api_url = pick(r'"dataRequestor"\s*:\s*\{[^}]*?"url"\s*:\s*"([^"]+)"') or _PIPL_CONSENT_API
    api_url = _decode_embedded_js_string(api_url)

    payload = {
        "uiflvr": int(uiflvr or 1),
        "uaid": uaid,
        "scid": int(scid),
        "hpgid": int(hpgid),
    }
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-ms-apiVersion": "2",
        "x-ms-apiTransport": "xhr",
        "hpgid": str(hpgid),
        "uaid": uaid,
        "Referer": page_url,
    }
    if eipt:
        headers["eipt"] = eipt
        headers["wlPreferIpt"] = "1"
    if tcxt:
        headers["tcxt"] = tcxt
    if canary:
        headers["canary"] = canary

    graph_oauth_log(log, "提交 Microsoft 个人信息跨境（PIPL）同意")
    try:
        consent_resp = session.post(api_url, json=payload, headers=headers, timeout=30)
    except Exception as exc:
        return {"ok": False, "detail": f"PIPL 同意请求异常: {exc}"}

    body_text = consent_resp.text or ""
    try:
        body_json = json.loads(body_text) if body_text.strip() else {}
    except Exception:
        body_json = {}

    if consent_resp.status_code != 200:
        return {
            "ok": False,
            "detail": f"PIPL 同意接口返回 HTTP {consent_resp.status_code}: {body_text[:160]}",
        }
    if isinstance(body_json, dict) and body_json.get("error"):
        err = body_json.get("error")
        code = err.get("code") if isinstance(err, dict) else err
        return {"ok": False, "detail": f"PIPL 同意接口返回错误: {str(code)[:80]}"}

    return {"ok": True, "success_url": success_url, "response": body_text[:200]}


def extract_graph_refresh_token(
    email: str,
    password: str,
    *,
    client_id: str = OAUTH_CLIENT_ID,
    redirect_uri: str = OAUTH_REDIRECT_URI,
    scope: str = GRAPH_EXTRACT_SCOPE,
    authority: str = GRAPH_EXTRACT_AUTHORITY,
    log: Optional[Callable[[str], None]] = None,
    session_factory: Optional[Callable[[], Any]] = None,
    proxy_url: str = None,
) -> Dict[str, Any]:
    """使用纯 HTTP OAuth2 授权码流程提取 Outlook refresh_token。"""
    try:
        session = session_factory() if session_factory else requests.Session()
        resolved_proxy = str(proxy_url or '').strip()
        if resolved_proxy:
            proxies = build_proxies(resolved_proxy)
            if proxies:
                session.proxies.update(proxies)
            # 已配置应用代理时避免与环境代理叠加
            session.trust_env = False
        else:
            session.trust_env = True
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            )
        })

        graph_oauth_log(log, f"获取 Microsoft 授权页面: {email}")
        log_outbound_proxy_usage(f'Outlook自动授权 {email}', resolved_proxy or '')
        if resolved_proxy:
            graph_oauth_log(log, f"OAuth 全程固定代理: {format_proxy_for_log(resolved_proxy)}")
        resp = session.get(
            build_graph_authorize_url(client_id, redirect_uri, scope, authority),
            timeout=30,
            allow_redirects=True,
        )
        text = resp.text or ""

        flow_token = ""
        sft_tag = re.search(r'sFTTag.*?value=\\?"([^"\\]+)', text, re.DOTALL)
        if sft_tag:
            flow_token = sft_tag.group(1)
        if not flow_token:
            ppft = re.search(r'name="PPFT"[^>]*value="([^"]+)"', text, re.IGNORECASE)
            if ppft:
                flow_token = ppft.group(1)
        if not flow_token:
            return make_graph_oauth_response(False, "无法提取 Flow Token", "未在授权页面找到 PPFT 字段")

        post_url = ""
        urlpost_match = re.search(r'"urlPost"\s*:\s*"([^"]+)"', text)
        if urlpost_match:
            post_url = urlpost_match.group(1).replace("\\u0026", "&")
        if not post_url:
            post_url = "https://login.live.com/ppsecure/post.srf"

        ctx = ""
        sctx_match = re.search(r'"sCtx"\s*:\s*"([^"]+)"', text)
        if sctx_match:
            ctx = sctx_match.group(1)

        graph_oauth_log(log, "提交 Microsoft 登录凭据")
        resp2 = session.post(
            post_url,
            data={
                "login": email,
                "loginfmt": email,
                "passwd": password,
                "PPFT": flow_token,
                "ctx": ctx,
                "type": "11",
                "LoginOptions": "3",
                "i13": "0",
                "CookieDisclosure": "0",
                "IsFidoSupported": "0",
                "isSignupPost": "0",
                "i19": "16393",
            },
            timeout=30,
            allow_redirects=False,
        )

        # 检测登录失败的情况
        post_html = resp2.text or ""
        post_url_check = getattr(resp2, "url", "") or post_url

        if resp2.status_code == 200 and "ppsecure/post.srf" in post_url_check:
            # 情况1：检查JavaScript错误变量和HTML错误元素
            error_markers = [
                (r'sErrTxt["\s:=]+["\']([^"\']+)', "JavaScript错误信息"),
                (r'<div[^>]*id=["\']error["\'][^>]*>([^<]+)', "错误提示框"),
                (r'data-bind=["\']text:\s*unsafe_(\w+)["\']', "验证失败"),
                (r'<div[^>]*class=["\'][^"\']*error[^"\']*["\'][^>]*>([^<]+)', "错误样式"),
            ]

            for pattern, error_type in error_markers:
                match = re.search(pattern, post_html, re.IGNORECASE | re.DOTALL)
                if match:
                    error_detail = match.group(1).strip() if match.lastindex and len(match.groups()) > 0 else error_type
                    # 清理HTML标签
                    error_detail = re.sub(r'<[^>]+>', '', error_detail).strip()
                    return make_graph_oauth_response(
                        False,
                        "Microsoft 登录失败",
                        f"{error_type}: {graph_oauth_safe_details(error_detail)}"
                    )

            # 情况2：没有重定向且停留在post.srf，检查是否返回了登录表单
            if not resp2.headers.get("Location"):
                # 如果页面包含密码输入框，说明登录失败返回了登录页面
                if re.search(r'name=["\']passwd["\']', post_html, re.IGNORECASE):
                    # 尝试提取更具体的错误信息
                    specific_errors = [
                        (r'incorrect|invalid|wrong', "密码不正确或账号不存在"),
                        (r'verify|verification|confirm', "需要额外验证"),
                        (r'suspicious|unusual', "检测到异常活动"),
                        (r'disabled|locked|blocked', "账号被锁定或禁用"),
                    ]

                    error_hint = "密码不正确、账号不存在或需要额外验证"
                    for pattern, hint in specific_errors:
                        if re.search(pattern, post_html, re.IGNORECASE):
                            error_hint = hint
                            break

                    return make_graph_oauth_response(
                        False,
                        "登录凭据验证失败",
                        f"提交凭据后返回了登录表单，通常表示{error_hint}。请手动登录 https://outlook.live.com 确认账号状态。"
                    )

        for _ in range(5):
            html = resp2.text or ""
            if ("DoSubmit" in html or ("fmHF" in html and "onload" in html)) and "action=" in html:
                form_action_match = re.search(r'action="([^"]+)"', html)
                if form_action_match:
                    form_action = form_action_match.group(1).replace("&amp;", "&")
                    graph_oauth_log(log, "处理 Microsoft 中间自动提交页面")
                    resp2 = session.post(
                        form_action,
                        data=extract_hidden_inputs(html),
                        timeout=30,
                        allow_redirects=False,
                    )
                    continue
            break

        auth_code = None
        for _ in range(15):
            while resp2.status_code in (301, 302, 303, 307):
                loc = resp2.headers.get("Location", "")
                if "localhost" in loc:
                    resp2 = make_light_response(loc)
                    break
                resp2 = session.get(loc, timeout=30, allow_redirects=False)

            current_url = getattr(resp2, "url", "") or ""
            text = resp2.text if getattr(resp2, "text", "") else ""

            if "localhost" in current_url and "code=" in current_url:
                params = urllib.parse.parse_qs(urllib.parse.urlparse(current_url).query)
                auth_code = params.get("code", [None])[0]
                if auth_code:
                    graph_oauth_log(log, "已捕获授权码")
                    break

            if "localhost" in current_url and "error" in current_url:
                params = urllib.parse.parse_qs(urllib.parse.urlparse(current_url).query)
                err = params.get("error_description", params.get("error", ["?"]))[0]
                return make_graph_oauth_response(False, "OAuth 错误", err)

            if "Consent/Update" in current_url or "Consent/update" in current_url:
                server_data = re.search(r'ServerData\s*=\s*(\{.*?\});', text, re.DOTALL)
                if not server_data:
                    return make_graph_oauth_response(False, "同意页面处理失败", "无法解析 ServerData")
                graph_oauth_log(log, "接受 Outlook 授权同意页面")
                sd = json.loads(server_data.group(1))
                resp2 = session.post(
                    current_url,
                    data={
                        "ucaction": "Yes",
                        "client_id": sd.get("sClientId", ""),
                        "scope": sd.get("sRawInputScopes", ""),
                        "cscope": sd.get("sRawInputGrantedScopes", ""),
                        "canary": sd.get("sCanary", ""),
                    },
                    timeout=30,
                    allow_redirects=False,
                )
                continue

            if "proofs/Add" in current_url or "proofs/add" in current_url:
                form_match = re.search(
                    r'<form[^>]*action="([^"]+)"[^>]*>(.*?)</form>',
                    text,
                    re.DOTALL | re.IGNORECASE,
                )
                if not form_match:
                    return make_graph_oauth_response(False, "安全信息页面处理失败", "无法找到表单")
                graph_oauth_log(log, "跳过 Microsoft 安全信息添加页面")
                form_data = extract_hidden_inputs(form_match.group(2))
                form_data["action"] = "Skip"
                resp2 = session.post(
                    absolute_form_action(form_match.group(1), current_url),
                    data=form_data,
                    timeout=30,
                    allow_redirects=False,
                )
                continue

            if "pipl/accrue" in current_url or "ChinaPIPLAccrual" in current_url:
                pipl_result = accept_china_pipl_consent(session, current_url, text, log=log)
                if not pipl_result.get("ok"):
                    return make_graph_oauth_response(
                        False,
                        "PIPL 同意页面处理失败",
                        pipl_result.get("detail") or "无法完成 Microsoft 个人信息跨境同意",
                    )
                graph_oauth_log(log, "已确认 Microsoft 个人信息跨境同意（PIPL）")
                success_url = pipl_result.get("success_url") or ""
                if not success_url:
                    return make_graph_oauth_response(False, "PIPL 同意页面处理失败", "未找到 successUrl")
                resp2 = session.get(success_url, timeout=30, allow_redirects=False)
                continue

            form_match = re.search(
                r'<form[^>]*action="([^"]+)"[^>]*>(.*?)</form>',
                text,
                re.DOTALL | re.IGNORECASE,
            )
            if form_match:
                form_action = absolute_form_action(form_match.group(1), current_url)
                form_data = extract_hidden_inputs(form_match.group(2))
                if "consent" in form_action.lower() or "consent" in current_url.lower():
                    graph_oauth_log(log, "提交通用同意表单")
                    form_data["ucaccept"] = "Yes"

                resp2 = session.post(form_action, data=form_data, timeout=30, allow_redirects=False)
                while resp2.status_code in (301, 302, 303, 307):
                    loc = resp2.headers.get("Location", "")
                    if "localhost" in loc:
                        resp2 = make_light_response(loc)
                        break
                    if not loc:
                        break
                    resp2 = session.get(loc, timeout=30, allow_redirects=False)
                continue

            if "account.live.com/Abuse" in current_url:
                return make_graph_oauth_response(
                    False,
                    "微软风控拦截",
                    "Microsoft 判定本次自动登录存在异常（Abuse），请稍后重试；"
                    "若持续出现，请先用浏览器正常登录该账号一次，10 分钟后再试。",
                )

            return make_graph_oauth_response(
                False,
                "授权流程卡住",
                f"在 {current_url[:100]} 无法继续 (status={resp2.status_code})",
            )

        if not auth_code:
            return make_graph_oauth_response(False, "未能获取授权码", "完成所有步骤但未捕获到授权码")

        graph_oauth_log(log, "使用授权码换取 Outlook token")
        token_resp = session.post(
            f"https://login.microsoftonline.com/{authority}/oauth2/v2.0/token",
            data={
                "client_id": client_id,
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "scope": scope,
            },
            timeout=30,
        )
        token_data = token_resp.json()

        if "access_token" not in token_data:
            err = token_data.get("error_description", token_data.get("error", "?"))
            return make_graph_oauth_response(False, "Token 换取失败", err)

        refresh_token = str(token_data.get("refresh_token") or "").strip()
        if not refresh_token:
            return make_graph_oauth_response(False, "未获取到 refresh_token", "响应中包含 access_token 但没有 refresh_token")

        graph_oauth_log(log, "已获取 Outlook refresh_token")
        return {
            "success": True,
            "refresh_token": refresh_token,
            "refresh_token_expires_in": token_data.get('refresh_token_expires_in'),
            "client_id": client_id,
        }
    except Exception as exc:
        return make_graph_oauth_response(False, f"异常: {type(exc).__name__}", str(exc))


def get_upload_account_for_graph_auth(account_id: int):
    db = get_db()
    return db.execute(
        '''
        SELECT id, email, password, is_authorized, remark, group_id, proxy_url, tag_ids
        FROM outlook_upload_accounts
        WHERE id = ?
        ''',
        (account_id,),
    ).fetchone()


def upsert_graph_authorized_account(email: str, password: str, client_id: str,
                                    refresh_token: str, *,
                                    refresh_token_expires_in: Any = None,
                                    group_id: Any = None,
                                    proxy_url: str = '',
                                    tag_ids: Any = None,
                                    remark: str = '',
                                    authorization_type: Optional[str] = None) -> Dict[str, Any]:
    db = get_db()
    existing = db.execute(
        'SELECT id, authorization_type FROM accounts WHERE LOWER(email) = ? LIMIT 1',
        (normalize_email_address(email),),
    ).fetchone()
    encrypted_password = encrypt_data(password) if password else password
    encrypted_refresh_token = encrypt_data(refresh_token) if refresh_token else refresh_token
    rt_anchor_now = datetime.now(OUTLOOK_REFRESH_TIMEZONE)
    rt_expiry = build_refresh_token_expiry(
        refresh_token_expires_in=refresh_token_expires_in,
        default_lifetime_days=get_refresh_token_default_lifetime_days(),
        now=rt_anchor_now,
    )
    rt_updated_at = format_refresh_token_datetime(rt_anchor_now)
    if authorization_type is None:
        normalized_authorization_type = normalize_outlook_authorization_type(
            existing['authorization_type'] if existing else ''
        )
    else:
        normalized_authorization_type = normalize_outlook_authorization_type(
            authorization_type,
            strict=True,
        )

    if existing:
        account_id = int(existing['id'])
        # 已有正式账号：仅覆盖授权相关字段，保留分组/标签/代理等业务字段
        db.execute(
            '''
            UPDATE accounts
            SET password = ?,
                client_id = ?,
                refresh_token = ?,
                account_type = 'outlook',
                provider = 'outlook',
                authorization_type = ?,
                refresh_token_updated_at = ?,
                refresh_token_expires_at = ?,
                last_refresh_status = 'never',
                last_refresh_error = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            ''',
            (encrypted_password, client_id, encrypted_refresh_token, normalized_authorization_type,
             rt_updated_at, rt_expiry, account_id),
        )
        return {"account_id": account_id, "created": False}

    resolved_group_id = resolve_upload_group_id(group_id)
    normalized_proxy = str(proxy_url or '').strip()
    cursor = db.execute(ACCOUNT_INSERT_SQL, build_account_insert_values(
        normalize_email_address(email),
        password,
        client_id,
        refresh_token,
        resolved_group_id,
        remark or '',
        'outlook',
        'outlook',
        IMAP_SERVER_NEW,
        IMAP_PORT,
        '',
        False,
        None,
        'active',
        normalized_proxy,
        '',
        '',
    ))
    account_id = int(cursor.lastrowid)
    apply_account_tag_ids(account_id, tag_ids, db)
    db.execute(
        '''
        UPDATE accounts
        SET authorization_type = ?,
            refresh_token_updated_at = ?,
            refresh_token_expires_at = ?,
            last_refresh_status = 'never',
            last_refresh_error = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        ''',
        (normalized_authorization_type, rt_updated_at, rt_expiry, account_id),
    )
    return {"account_id": account_id, "created": True}


def mark_upload_account_authorized(account_id: int) -> None:
    get_db().execute(
        '''
        UPDATE outlook_upload_accounts
        SET is_authorized = 1,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        ''',
        (account_id,),
    )


def save_graph_authorization_result(upload_row: Any, client_id: str,
                                    refresh_token: str,
                                    refresh_token_expires_in: Any = None,
                                    authorization_type: Optional[str] = None) -> Dict[str, Any]:
    email = str(upload_row['email'] or '').strip()
    password = get_upload_account_plain_password(upload_row)
    row_data = dict(upload_row) if hasattr(upload_row, 'keys') else {}
    save_result = upsert_graph_authorized_account(
        email,
        password,
        client_id,
        refresh_token,
        refresh_token_expires_in=refresh_token_expires_in,
        group_id=row_data.get('group_id'),
        proxy_url=row_data.get('proxy_url') or '',
        tag_ids=decode_upload_tag_ids(row_data.get('tag_ids')),
        remark=str(row_data.get('remark') or ''),
        authorization_type=authorization_type,
    )
    mark_upload_account_authorized(int(upload_row['id']))
    get_db().commit()
    return save_result


# ==================== 浏览器自动授权（Playwright 驱动本机 Chrome/Edge） ====================
# 网页 JS 无法跨域填写 Microsoft 登录页，因此由本地服务端启动一个真实的浏览器窗口，
# 自动输入账号密码并把授权回调交回服务端换取 token。

BROWSER_OAUTH_LOGIN_TIMEOUT = int(os.getenv("OUTLOOK_BROWSER_OAUTH_TIMEOUT", "300") or 300)

_BROWSER_EMAIL_SELECTORS = (
    "#usernameEntry",
    "#i0116",
    'input[name="loginfmt"]',
    'input[type="email"]',
)
_BROWSER_PASSWORD_SELECTORS = (
    "#passwordEntry",
    "#i0118",
    'input[name="passwd"]',
    'input[type="password"]',
)
_BROWSER_NEXT_BUTTON_SELECTORS = (
    "#idSIButton9",
    "#nextButton",
    'button:has-text("下一步")',
    'button:has-text("Next")',
    'button:has-text("登录")',
    'button:has-text("Sign in")',
    'input[type="submit"]',
)


def _playwright_proxy_settings(proxy_url: str) -> Optional[Dict[str, str]]:
    """把项目里的代理地址转换成 Playwright 需要的 proxy 字典。"""
    text = str(proxy_url or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlparse(text)
    if not parsed.hostname:
        return None
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    proxy: Dict[str, str] = {"server": server}
    if parsed.username:
        proxy["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        proxy["password"] = urllib.parse.unquote(parsed.password)
    return proxy


def _launch_browser_for_oauth(playwright: Any, proxy_url: str = "", browser_path: str = "") -> Any:
    """启动一个可见的 Chrome/Edge 窗口。

    优先使用设置里指定的浏览器可执行文件路径（browser_path）；
    未配置或该路径启动失败时，依次尝试系统 Chrome、Edge 与常见安装路径。
    """
    proxy = _playwright_proxy_settings(proxy_url)
    launch_args = ["--disable-blink-features=AutomationControlled", "--start-maximized"]
    errors = []
    configured = str(browser_path or "").strip().strip('"')
    if configured:
        try:
            return playwright.chromium.launch(
                executable_path=configured,
                headless=False,
                proxy=proxy,
                args=launch_args,
            )
        except Exception as exc:
            errors.append(f"{configured}: {exc}")
    for channel in ("chrome", "msedge"):
        try:
            return playwright.chromium.launch(
                channel=channel,
                headless=False,
                proxy=proxy,
                args=launch_args,
            )
        except Exception as exc:
            errors.append(f"{channel}: {exc}")
    for executable in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if not os.path.exists(executable):
            continue
        try:
            return playwright.chromium.launch(
                executable_path=executable,
                headless=False,
                proxy=proxy,
                args=launch_args,
            )
        except Exception as exc:
            errors.append(f"{executable}: {exc}")
    detail = "；".join(str(item)[:160] for item in errors[-3:]) or "未找到可用的 Chrome/Edge"
    raise RuntimeError("无法启动本机浏览器（需要桌面环境与 Chrome 或 Edge）：" + detail)


def _first_visible_locator(page: Any, selectors: Any, timeout_ms: int = 0) -> Any:
    """轮询返回第一个可见的候选元素，超时返回 None。"""
    deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
    while True:
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if locator.count() and locator.is_visible():
                    return locator
            except Exception:
                continue
        if timeout_ms <= 0 or time.monotonic() >= deadline:
            return None
        try:
            page.wait_for_timeout(300)
        except Exception:
            return None


def _click_first_visible(page: Any, selectors: Any, *, log: Optional[Callable[[str], None]] = None,
                         message: str = "") -> bool:
    locator = _first_visible_locator(page, selectors, timeout_ms=0)
    if locator is None:
        return False
    try:
        locator.click(timeout=5000)
    except Exception:
        return False
    if log and message:
        graph_oauth_log(log, message)
    return True


def browser_authorize_outlook(email: str, password: str, *, client_id: str, redirect_uri: str,
                              scope: str, authority: str, proxy_url: str = "",
                              log: Optional[Callable[[str], None]] = None,
                              timeout_seconds: int = BROWSER_OAUTH_LOGIN_TIMEOUT,
                              authorize_url: str = "", browser_path: str = "") -> Dict[str, Any]:
    """打开可见浏览器自动登录 Microsoft，返回授权码（用于换 token）。"""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        return make_graph_oauth_response(
            False,
            "浏览器自动授权不可用",
            "未安装 playwright，请先执行 pip install playwright；该功能还需要本机安装 Chrome 或 Edge。",
        )

    if not authorize_url:
        authorize_url = build_graph_authorize_url(client_id, redirect_uri, scope, authority)
    redirect_prefix = str(redirect_uri or "").rstrip("/")
    captured: Dict[str, str] = {}

    def _handle_redirect(route: Any) -> None:
        try:
            url = route.request.url
            if url.startswith(redirect_prefix):
                captured.setdefault("url", url)
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body='<meta charset="utf-8"><h2>授权已完成，可以关闭此标签页。</h2>',
                )
            else:
                route.continue_()
        except Exception:
            try:
                route.continue_()
            except Exception:
                pass

    browser = None
    try:
        with sync_playwright() as playwright:
            browser = _launch_browser_for_oauth(playwright, proxy_url, browser_path)
            context = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 900})
            try:
                # 用 glob 前缀匹配，确保带 ?code=... 的回调也能被拦截
                context.route(redirect_prefix + "**", _handle_redirect)
            except Exception:
                pass

            page = context.new_page()
            page.set_default_timeout(15000)
            graph_oauth_log(log, "已打开浏览器窗口，正在加载 Microsoft 登录页")
            try:
                page.goto(authorize_url, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                graph_oauth_log(log, f"打开登录页时出现提示（继续尝试）: {exc}")

            email_input = _first_visible_locator(page, _BROWSER_EMAIL_SELECTORS, timeout_ms=45000)
            if email_input is None:
                return make_graph_oauth_response(
                    False, "浏览器自动授权失败",
                    f"未找到邮箱输入框（当前页面 {str(getattr(page, 'url', ''))[:120]}）",
                )
            email_input.fill(email)
            graph_oauth_log(log, "已自动填写邮箱")
            _click_first_visible(page, _BROWSER_NEXT_BUTTON_SELECTORS, log=log, message="已点击「下一步」")

            password_input = _first_visible_locator(page, _BROWSER_PASSWORD_SELECTORS, timeout_ms=45000)
            if password_input is None:
                return make_graph_oauth_response(
                    False, "浏览器自动授权失败",
                    "未找到密码输入框，账号可能不存在或登录页结构已变化",
                )
            password_input.fill(password)
            graph_oauth_log(log, "已自动填写密码")
            _click_first_visible(page, _BROWSER_NEXT_BUTTON_SELECTORS, log=log, message="已提交登录")

            deadline = time.monotonic() + max(30, int(timeout_seconds or 300))
            last_hint = 0.0
            while time.monotonic() < deadline:
                if captured.get("url"):
                    break
                # PIPL 个人信息跨境同意页
                _click_first_visible(page, ("#piplConsentContinue",))
                # 授权同意 / 权限确认
                _click_first_visible(
                    page,
                    ("#idBtn_Accept", "#acceptButton", 'button:has-text("接受")', 'button:has-text("Accept")'),
                )
                # passkey 提示：切回密码登录
                _click_first_visible(
                    page,
                    ('a:has-text("使用密码")', 'a:has-text("Use your password")', "#idA_PWD_SwitchToPassword"),
                )
                # 「保持登录状态?」
                if _first_visible_locator(page, ("#idBtn_Back",), timeout_ms=0) is not None:
                    _click_first_visible(page, ("#idBtn_Back", "#idSIButton9"), log=log, message="已跳过「保持登录状态」")
                try:
                    current_url = str(page.url or "")
                except Exception:
                    current_url = ""
                if "account.live.com/Abuse" in current_url:
                    return make_graph_oauth_response(
                        False, "微软风控拦截",
                        "Microsoft 判定本次自动登录存在异常（Abuse），请稍后重试或更换网络后再试。",
                    )
                if "oauth20_authorize.srf" in current_url and "error=" in current_url:
                    return make_graph_oauth_response(False, "Microsoft 授权被拒绝", current_url[:300])
                if time.monotonic() - last_hint > 15:
                    last_hint = time.monotonic()
                    graph_oauth_log(log, "等待浏览器中完成登录/验证（如出现验证码或两步验证，请在新窗口手动完成）")
                try:
                    page.wait_for_timeout(700)
                except Exception:
                    break

            if not captured.get("url"):
                try:
                    hint = str(page.url or "")[:200]
                except Exception:
                    hint = ""
                return make_graph_oauth_response(
                    False, "浏览器自动授权超时",
                    f"在 {hint} 等待授权回调超时，请重试并留意是否有验证码/两步验证需要手动完成。",
                )

            parsed = urllib.parse.urlparse(captured["url"])
            params = urllib.parse.parse_qs(parsed.query)
            auth_code = str((params.get("code") or [""])[0]).strip()
            if not auth_code:
                error_text = str(
                    (params.get("error_description") or params.get("error") or [""])[0]
                ).strip()
                return make_graph_oauth_response(
                    False, "未能获取授权码", (error_text or captured["url"])[:300],
                )
            graph_oauth_log(log, "已从浏览器捕获授权回调，正在换取 token")
            return {
                "success": True,
                "code": auth_code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "scope": scope,
                "authority": authority,
            }
    except Exception as exc:
        return make_graph_oauth_response(
            False, f"浏览器自动授权异常: {type(exc).__name__}", str(exc),
        )
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def exchange_graph_authorization_code(code: str, *, client_id: str, redirect_uri: str,
                                      scope: str, authority: str,
                                      session: Any = None) -> Dict[str, Any]:
    """用浏览器拿到的 authorization code 换取 refresh_token。"""
    try:
        http_session = session or requests.Session()
        token_resp = http_session.post(
            f"https://login.microsoftonline.com/{authority}/oauth2/v2.0/token",
            data={
                "client_id": client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "scope": scope,
            },
            timeout=30,
        )
        try:
            token_data = token_resp.json()
        except Exception:
            return make_graph_oauth_response(
                False, "Token 换取失败", f"HTTP {token_resp.status_code}: {(token_resp.text or '')[:200]}",
            )
        if "access_token" not in token_data:
            err = token_data.get("error_description", token_data.get("error", "?"))
            return make_graph_oauth_response(False, "Token 换取失败", str(err))
        refresh_token = str(token_data.get("refresh_token") or "").strip()
        if not refresh_token:
            return make_graph_oauth_response(
                False, "未获取到 refresh_token", "响应中包含 access_token 但没有 refresh_token",
            )
        return {
            "success": True,
            "refresh_token": refresh_token,
            "refresh_token_expires_in": token_data.get("refresh_token_expires_in"),
            "client_id": client_id,
        }
    except Exception as exc:
        return make_graph_oauth_response(False, f"异常: {type(exc).__name__}", str(exc))


def _finish_graph_oauth_authorization(*, upload_row: Any, client_id: str, refresh_token: str,
                                      refresh_token_expires_in: Any, mode: str,
                                      auth_proxy_url: str, emit: Callable[[Dict[str, Any]], None],
                                      log: Callable[[str], None]) -> None:
    """验证 refresh_token 并保存到正式账号（浏览器 / HTTP 两种引擎共用）。"""
    mode_label = graph_oauth_mode_label(mode)
    log(f"验证 {mode_label} refresh_token")
    refresh_result = test_refresh_token(
        client_id,
        refresh_token,
        proxy_url=auth_proxy_url,
        authorization_type=mode,
    )
    try:
        ok, error_msg, rotated_refresh_token, actual_channel = refresh_result[:4]
        refresh_token_expires_in = (
            refresh_result[4] if len(refresh_result) > 4 else refresh_token_expires_in
        )
    except (TypeError, ValueError):
        ok, error_msg, rotated_refresh_token = refresh_result
        actual_channel = mode
    actual_channel = normalize_outlook_authorization_type(actual_channel)
    if not ok:
        emit({
            "type": "error",
            "success": False,
            "mode": mode,
            "message": f"{mode_label} refresh_token 验证失败",
            "details": graph_oauth_safe_details(error_msg),
        })
        emit({"type": "complete", "success": False})
        return

    token_to_save = rotated_refresh_token or refresh_token
    save_result = save_graph_authorization_result(
        upload_row,
        client_id,
        token_to_save,
        refresh_token_expires_in=refresh_token_expires_in,
        authorization_type=actual_channel or mode,
    )
    emit({
        "type": "success",
        "success": True,
        "mode": mode,
        "authorization_type": actual_channel or mode,
        "email": str(upload_row["email"] or "").strip(),
        "account_id": save_result["account_id"],
        "created": save_result["created"],
        "client_id": client_id,
        "message": "授权成功，已保存到正式账号",
    })
    emit({"type": "complete", "success": True})


def run_browser_oauth_task(account_id: int, output_queue: "queue.Queue[Dict[str, Any] | object]",
                           mode: str = "graph") -> None:
    """使用本机可见浏览器自动登录并完成授权。"""

    def emit(payload: Dict[str, Any]) -> None:
        output_queue.put(payload)

    def log(message: str) -> None:
        emit({"type": "log", "message": graph_oauth_safe_details(message)})

    with app.app_context():
        try:
            requested_mode = normalize_graph_oauth_mode(mode)
            # 自动授权固定使用 GraphAPI（common 权威 + Graph scope），忽略 IMAP 模式选择
            mode = "graph"
            upload_row = get_upload_account_for_graph_auth(account_id)
            if not upload_row:
                emit({"type": "error", "success": False, "mode": mode, "message": "上传账号不存在"})
                emit({"type": "complete", "success": False})
                return

            email = str(upload_row["email"] or "").strip()
            password = get_upload_account_plain_password(upload_row)
            if not email or not password:
                emit({"type": "error", "success": False, "mode": mode, "message": "邮箱或密码为空"})
                emit({"type": "complete", "success": False})
                return

            mode_label = graph_oauth_mode_label(mode)
            scope = GRAPH_EXTRACT_GRAPH_SCOPE
            proxy_config = get_upload_account_resolved_proxy_config(upload_row)
            auth_proxy_url = proxy_config.get("proxy_url", "") or ""
            browser_path = str(get_setting(AUTO_AUTH_BROWSER_PATH_SETTING, "") or "").strip().strip('"')
            emit({
                "type": "start",
                "email": email,
                "mode": mode,
                "message": f"开始 {mode_label} 浏览器自动授权",
            })
            log(f"授权模式: {mode_label}（自动授权固定使用 GraphAPI）")
            log(f"授权 Scope: {scope}")
            if requested_mode != "graph":
                log("已忽略弹窗中选择的 IMAP 授权模式：自动授权统一走 GraphAPI")
            if browser_path:
                log(f"使用设置中的浏览器路径: {browser_path}")
            else:
                log("未设置浏览器路径，自动查找本机 Chrome/Edge")
            log("正在启动本机浏览器（Chrome/Edge），请勿关闭弹出的窗口")
            if auth_proxy_url:
                log("使用上传账号/分组代理进行自动授权")

            result = browser_authorize_outlook(
                email,
                password,
                client_id=OAUTH_CLIENT_ID,
                redirect_uri=OAUTH_REDIRECT_URI,
                scope=scope,
                authority=AUTO_AUTH_AUTHORITY,
                proxy_url=auth_proxy_url,
                log=log,
                browser_path=browser_path,
            )
            if not result.get("success"):
                emit({
                    "type": "error",
                    "success": False,
                    "mode": mode,
                    "message": graph_oauth_safe_details(result.get("error") or "授权失败"),
                    "details": graph_oauth_safe_details(result.get("details") or ""),
                })
                emit({"type": "complete", "success": False})
                return

            token_result = exchange_graph_authorization_code(
                str(result.get("code") or ""),
                client_id=str(result.get("client_id") or OAUTH_CLIENT_ID),
                redirect_uri=str(result.get("redirect_uri") or OAUTH_REDIRECT_URI),
                scope=str(result.get("scope") or scope),
                authority=str(result.get("authority") or AUTO_AUTH_AUTHORITY),
            )
            if not token_result.get("success"):
                emit({
                    "type": "error",
                    "success": False,
                    "mode": mode,
                    "message": graph_oauth_safe_details(token_result.get("error") or "授权失败"),
                    "details": graph_oauth_safe_details(token_result.get("details") or ""),
                })
                emit({"type": "complete", "success": False})
                return
            log("已获取 Outlook refresh_token")

            _finish_graph_oauth_authorization(
                upload_row=upload_row,
                client_id=str(token_result.get("client_id") or ""),
                refresh_token=str(token_result.get("refresh_token") or ""),
                refresh_token_expires_in=token_result.get("refresh_token_expires_in"),
                mode=mode,
                auth_proxy_url=auth_proxy_url,
                emit=emit,
                log=log,
            )
        except Exception as exc:
            try:
                get_db().rollback()
            except Exception:
                pass
            emit({
                "type": "error",
                "success": False,
                "mode": normalize_graph_oauth_mode(mode),
                "message": "浏览器授权任务异常",
                "details": graph_oauth_safe_details(str(exc)),
            })
            emit({"type": "complete", "success": False})
        finally:
            output_queue.put(GRAPH_OAUTH_DONE)


def run_graph_oauth_task(account_id: int, output_queue: "queue.Queue[Dict[str, Any] | object]",
                         mode: str = "graph") -> None:
    def emit(payload: Dict[str, Any]) -> None:
        output_queue.put(payload)

    def log(message: str) -> None:
        emit({"type": "log", "message": graph_oauth_safe_details(message)})

    with app.app_context():
        try:
            mode = normalize_graph_oauth_mode(mode)
            upload_row = get_upload_account_for_graph_auth(account_id)
            if not upload_row:
                emit({"type": "error", "success": False, "mode": mode, "message": "上传账号不存在"})
                emit({"type": "complete", "success": False})
                return

            email = str(upload_row['email'] or '').strip()
            password = get_upload_account_plain_password(upload_row)
            if not email or not password:
                emit({"type": "error", "success": False, "mode": mode, "message": "邮箱或密码为空"})
                emit({"type": "complete", "success": False})
                return

            mode_label = graph_oauth_mode_label(mode)
            scope = GRAPH_EXTRACT_SCOPE_BY_MODE[mode]
            proxy_config = get_upload_account_resolved_proxy_config(upload_row)
            # OAuth 多跳必须固定同一主代理；不做中途 failover
            auth_proxy_url = proxy_config.get('proxy_url', '') or ''
            emit({
                "type": "start",
                "email": email,
                "mode": mode,
                "message": f"开始 {mode_label} OAuth 授权",
            })
            log(f"授权模式: {mode_label}")
            log(f"授权 Scope: {scope}")
            if auth_proxy_url:
                log("使用上传账号/分组代理进行自动授权")
            result = extract_graph_refresh_token(
                email,
                password,
                scope=scope,
                log=log,
                proxy_url=auth_proxy_url,
            )
            if not result.get("success"):
                emit({
                    "type": "error",
                    "success": False,
                    "mode": mode,
                    "message": graph_oauth_safe_details(result.get("error") or "授权失败"),
                    "details": graph_oauth_safe_details(result.get("details") or ""),
                })
                emit({"type": "complete", "success": False})
                return

            client_id = str(result.get("client_id") or "").strip()
            refresh_token = str(result.get("refresh_token") or "").strip()
            _finish_graph_oauth_authorization(
                upload_row=upload_row,
                client_id=client_id,
                refresh_token=refresh_token,
                refresh_token_expires_in=result.get("refresh_token_expires_in"),
                mode=mode,
                auth_proxy_url=auth_proxy_url,
                emit=emit,
                log=log,
            )
        except Exception as exc:
            try:
                get_db().rollback()
            except Exception:
                pass
            emit({
                "type": "error",
                "success": False,
                "mode": normalize_graph_oauth_mode(mode),
                "message": "授权任务异常",
                "details": graph_oauth_safe_details(str(exc)),
            })
            emit({"type": "complete", "success": False})
        finally:
            output_queue.put(GRAPH_OAUTH_DONE)


@app.route('/api/oauth/graph-extract-token', methods=['POST'])
@login_required
def api_graph_extract_token():
    data = request.get_json(silent=True) or {}
    raw_account_id = data.get('account_id')
    try:
        account_id = int(raw_account_id)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'account_id 不能为空'}), 400

    row = get_upload_account_for_graph_auth(account_id)
    if not row:
        return jsonify({'success': False, 'error': '上传账号不存在'}), 404
    if not str(row['email'] or '').strip() or not str(row['password'] or ''):
        return jsonify({'success': False, 'error': '邮箱或密码为空'}), 400

    mode = normalize_graph_oauth_mode(data.get('mode'))
    engine = normalize_graph_oauth_engine(data.get('engine'))
    task_id = uuid.uuid4().hex
    GRAPH_OAUTH_TASKS[task_id] = {'account_id': account_id, 'mode': mode, 'engine': engine}
    return jsonify({
        'success': True,
        'task_id': task_id,
        'mode': mode,
        'engine': engine,
        'stream_url': f'/api/oauth/graph-extract-token/{task_id}/stream',
    })


@app.route('/api/oauth/graph-extract-token/<task_id>/stream', methods=['GET'])
@login_required
def api_graph_extract_token_stream(task_id: str):
    task = GRAPH_OAUTH_TASKS.pop(task_id, None)
    if not task:
        return Response(
            graph_oauth_sse({'type': 'error', 'success': False, 'message': '授权任务不存在或已过期'})
            + graph_oauth_sse({'type': 'complete', 'success': False}),
            mimetype='text/event-stream',
        )

    def generate():
        output_queue: "queue.Queue[Dict[str, Any] | object]" = queue.Queue()
        engine = normalize_graph_oauth_engine(task.get('engine'))
        worker_target = run_browser_oauth_task if engine == 'browser' else run_graph_oauth_task
        worker = threading.Thread(
            target=worker_target,
            args=(int(task['account_id']), output_queue, normalize_graph_oauth_mode(task.get('mode'))),
            name=f"graph-oauth-{task_id[:8]}",
            daemon=True,
        )
        worker.start()

        while True:
            payload = output_queue.get()
            if payload is GRAPH_OAUTH_DONE:
                break
            yield graph_oauth_sse(payload)
        worker.join(timeout=1)

    return Response(stream_with_context(generate()), mimetype='text/event-stream')
