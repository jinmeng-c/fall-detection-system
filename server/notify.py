# -*- coding: utf-8 -*-
"""
告警通知模块：邮件为主通道（控制台兜底），短信 / 语音代码保留，等资质
================================================================
用途：跌倒事件确认后，通知紧急联系人。

支持的渠道（配哪个走哪个，没配的自动跳过，绝不因为没配而崩溃）：
    - console ：只打印（零配置，永远可用，用于本地联调/演示兜底）
    - email   ：SMTP 邮件（免费、无需注册，收件人只要填个邮箱，支持多人）
    - sms     ：腾讯云短信（⚠ 需企业/事业单位主体资质，个人账号办不下来）
    - voice   ：腾讯云语音通知（⚠ 同上，个人认证不支持申请语音模板）

多联系人分发规则（见 notify_fall）：
    · 邮件：所有填了邮箱的联系人都会收到（合成一封邮件多收件人，只发一次）
    · 短信 / 语音：只发主要联系人（等资质下发后再打开 enabled）

配置要点：
    · SMTP 授权码写在下面 email 段 —— 这是服务器本地文件，不会下发到浏览器
    · 收件人邮箱存在网页「紧急联系人」里（device_config.json，随联系人维护）
    · ⚠ 腾讯云服务器默认封禁 25 端口出站，SMTP 必须走 465（SSL），否则一直超时

依赖：无（腾讯云签名用标准库 hashlib/hmac 自己实现；邮件只用标准库 smtplib）
"""

import hashlib
import hmac
import json
import smtplib
import time
import urllib.parse
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

# ============================================================
# 配置区
# ============================================================
CONFIG = {
    # ---------- 总开关 ----------
    "ENABLED": True,

    # ---------- console：永远可用的兜底 ----------
    "console": {"enabled": True},
    # ---------- 邮件（推荐主力通道）----------
    # QQ 邮箱：设置 → 账户 → 开启 SMTP 服务 → 生成「授权码」（不是登录密码）
    #   smtp_host = smtp.qq.com       端口 465 (SSL)
    # 163 邮箱：smtp.163.com          端口 465 (SSL)
    # 腾讯企业邮：smtp.exmail.qq.com  端口 465 (SSL)
    "email": {
        "enabled": True,            # 填了 user/password 再打开
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "use_ssl": True,            # 腾讯云封 25 端口，必须走 465 SSL
        "user": "user@example.com",  # 发件邮箱（发送方）
        "password": "mhfyhfyahtmkcbdc",  # 16 位授权码，不是 QQ 登录密码
        "from_name": "跌倒检测系统",
    },

    # ---------- 腾讯云短信（需资质，暂不可用）----------
    "sms": {
        "enabled": False,
        "secret_id": "",
        "secret_key": "",
        "region": "ap-guangzhou",
        "sdk_app_id": "",          # 短信控制台 → 应用管理 → SDKAppID
        "sign_name": "",           # 已审核通过的短信签名
        "template_id": "",         # 已审核通过的正文模板ID
        "template_params": ["{address}"],
    },

    # ---------- 腾讯云语音通知（需资质，暂不可用）----------
    "voice": {
        "enabled": False,
        "secret_id": "",
        "secret_key": "",
        "region": "ap-guangzhou",
        "sdk_app_id": "",
        "template_id": "",
        "template_params": ["{address}"],
        "caller_number": "",       # 被叫显号（可选，需已申请号码；留空用平台默认）
        "play_times": 2,           # 重复播放次数，老人听不清可调大
    },
}

_TENCENT_ENDPOINTS = {
    "sms": ("sms.tencentcloudapi.com", "2019-07-11", "SendSms"),
    "voice": ("vms.tencentcloudapi.com", "2020-09-02", "SendCodeVoice"),
}


# ============================================================
# 腾讯云 TC3-HMAC-SHA256 签名（纯标准库实现）
# ============================================================
def _sign(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _tencent_request(kind, payload, secret_id, secret_key, region):
    """向腾讯云 API 发一个已签名的请求，返回 (成功?, 响应文本)"""
    import urllib.request

    host, version, action = _TENCENT_ENDPOINTS[kind]
    service = host.split(".")[0]
    timestamp = int(time.time())
    date = time.strftime("%Y-%m-%d", time.gmtime(timestamp))

    payload_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    # 1. 拼接规范请求串
    canonical_headers = "content-type:application/json; charset=utf-8\nhost:%s\nx-tc-action:%s\n" % (
        host, action.lower())
    signed_headers = "content-type;host;x-tc-action"
    hashed_payload = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
    canonical_request = "POST\n/\n\n%s\n%s\n%s" % (
        canonical_headers, signed_headers, hashed_payload)

    # 2. 拼接待签名字符串
    algorithm = "TC3-HMAC-SHA256"
    credential_scope = "%s/%s/tc3_request" % (date, service)
    hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = "%s\n%d\n%s\n%s" % (
        algorithm, timestamp, credential_scope, hashed_canonical)

    # 3. 计算签名
    secret_date = _sign(("TC3" + secret_key).encode("utf-8"), date)
    secret_service = _sign(secret_date, service)
    secret_signing = _sign(secret_service, "tc3_request")
    signature = hmac.new(secret_signing, string_to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()

    # 4. 拼接 Authorization
    authorization = "%s Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (
        algorithm, secret_id, credential_scope, signed_headers, signature)

    headers = {
        "Authorization": authorization,
        "Content-Type": "application/json; charset=utf-8",
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(timestamp),
        "X-TC-Version": version,
        "X-TC-Region": region,
    }

    req = urllib.request.Request(
        "https://" + host, data=payload_str.encode("utf-8"),
        headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8")
        data = json.loads(body)
        r = data.get("Response", {})
        if "Error" in r:
            return False, "%s: %s" % (r["Error"].get("Code"), r["Error"].get("Message"))
        return True, body
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


# ============================================================
# 各渠道实现
# ============================================================
def _render(params, ctx):
    """模板参数里的 {address} {name} {time} 占位符替换"""
    out = []
    for p in params:
        s = str(p)
        for k, v in ctx.items():
            s = s.replace("{%s}" % k, str(v))
        out.append(s)
    return out


def _send_console(phones, ctx, text):
    print("[通知-控制台] 目标 %s | %s" % ("、".join(phones), text))
    return True, "console"
def _email_once(cfg, to_addrs, msg_str, host, port, user, password):
    """一次 SMTP 发送，返回 (成功?, 错误描述)"""
    try:
        if cfg.get("use_ssl", True):
            srv = smtplib.SMTP_SSL(host, port, timeout=20)
        else:
            srv = smtplib.SMTP(host, port, timeout=20)
            srv.starttls()
        try:
            srv.login(user, password)
            srv.sendmail(user, to_addrs, msg_str)
        finally:
            try:
                srv.quit()
            except Exception:
                pass
        return True, ""
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def _send_email(cfg, to_addrs, ctx, text):
    """SMTP 发邮件。

    先尝试一次性发给所有收件人；若因为「某个收件人不存在」被整体拒收
    （常见于 550 / recipient 相关错误），则退化为逐个发送，
    保证一个填错的邮箱不会连累其他家属收不到告警。
    """
    host = (cfg.get("smtp_host") or "").strip()
    user = (cfg.get("user") or "").strip()
    password = (cfg.get("password") or "").strip()
    if not (host and user and password):
        return False, "未配置发件邮箱（smtp_host / user / password）"
    if not to_addrs:
        return False, "没有收件人邮箱"

    try:
        port = int(cfg.get("smtp_port") or 465)
    except (TypeError, ValueError):
        port = 465

    try:
        msg = MIMEText(text, "plain", "utf-8")
        msg["Subject"] = Header("【%s】%s" % (ctx.get("kind", "跌倒告警"),
                                           ctx.get("time", "")), "utf-8")
        msg["From"] = formataddr((cfg.get("from_name") or "跌倒检测系统", user))
        msg["To"] = ", ".join(to_addrs)
        msg_str = msg.as_string()
    except Exception as e:
        return False, "构造邮件失败: %s" % e

    # 第一次：一次性发全部（失败多为限流，隔 3 秒重试一次）
    ok, err = _email_once(cfg, to_addrs, msg_str, host, port, user, password)
    if ok:
        return True, "已发送给 %d 人" % len(to_addrs)
    ok2, err2 = _email_once(cfg, to_addrs, msg_str, host, port, user, password) \
        if "unexpectedly closed" in err else (False, err)
    if ok2:
        return True, "已发送给 %d 人（第 2 次尝试成功）" % len(to_addrs)

    detail = err2 or err
    low = detail.lower()
    recipient_issue = ("550" in detail or "recipient" in low or "mailbox" in low
                       or "user unknown" in low)

    # 多人且问题出在收件人 → 逐个发，能发几个算几个
    if len(to_addrs) > 1 and recipient_issue:
        sent, failed = [], []
        for addr in to_addrs:
            o, e = _email_once(cfg, [addr], msg_str, host, port, user, password)
            if o:
                sent.append(addr)
            else:
                failed.append("%s(%s)" % (addr, str(e)[:60]))
        if sent:
            msg_out = "已发送 %d/%d 人" % (len(sent), len(to_addrs))
            if failed:
                msg_out += "；失败: " + "; ".join(failed)[:140]
            return True, msg_out
        return False, "全部收件人被拒: " + "; ".join(failed)[:200]

    return False, detail


def _send_sms(cfg, phones, ctx):
    params = _render(cfg.get("template_params", []), ctx)
    payload = {
        "PhoneNumberSet": ["+86" + p for p in phones if p],
        "SmsSdkAppId": cfg["sdk_app_id"],
        "SignName": cfg["sign_name"],
        "TemplateId": cfg["template_id"],
        "TemplateParamSet": params,
    }
    return _tencent_request("sms", payload, cfg["secret_id"], cfg["secret_key"],
                            cfg.get("region", "ap-guangzhou"))


def _send_voice(cfg, phones, ctx):
    params = _render(cfg.get("template_params", []), ctx)
    results = []
    for p in phones:
        if not p:
            continue
        payload = {
            "CalledNumber": "+86" + p,
            "CallerNumber": cfg.get("caller_number", ""),
            "CallType": 0,                      # 0=文本转语音
            "TemplateId": cfg["template_id"],
            "TemplateParamSet": params,
            "PlayTimes": cfg.get("play_times", 2),
            "SessionContext": "fall-alarm",
        }
        if not payload["CallerNumber"]:
            payload.pop("CallerNumber")
        results.append(_tencent_request("voice", payload, cfg["secret_id"],
                                        cfg["secret_key"],
                                        cfg.get("region", "ap-guangzhou")))
    if not results:
        return False, "没有有效被叫号码"
    ok = any(r[0] for r in results)
    return ok, "; ".join(r[1] for r in results)[:300]


# ============================================================
# 对外入口
# ============================================================
def phone_block(contacts):
    """
    告警正文末尾附上「其他成员的手机号」。

    为什么不只发给主联系人：家属收到邮件时往往赶不到现场，
    需要立刻打电话给离得近的人，所以把已启用、且填了手机号的账号都列出来。
    没有手机号的账号直接跳过；一个都没有时返回空串，正文与原来一致。
    """
    rows, seen = [], set()
    for c in (contacts or []):
        phone = str(c.get("phone", "")).strip()
        if not phone:
            continue
        name = str(c.get("name", "")).strip() or "未填姓名"
        key = (name, phone)
        if key in seen:
            continue
        seen.add(key)
        rows.append("  %s　%s" % (name, phone))
    if not rows:
        return ""
    return ("\n\n若您无法立即到场，可电话联系以下成员（共 %d 人）：\n%s\n"
            "（系统自动附带：仅列出已启用且填写了手机号的账号）"
            % (len(rows), "\n".join(rows)))


def notify_fall(contacts, address="", event_time="", log=None, event_type="fall"):
    """
    发送跌倒告警。contacts: [{"name":.., "phone":.., "email":..}]

    返回：[{"channel":..., "target":..., "contact":..., "ok":bool, "detail":...}]
    任何渠道失败都不会抛出异常，只记录结果。
    """
    results = []
    cfg = CONFIG

    def _log(msg):
        if log:
            log(msg)
        else:
            print(msg)

    def _record(channel, target, ok, detail, contact=""):
        results.append({"channel": channel, "target": target, "contact": contact,
                        "ok": bool(ok), "detail": str(detail)[:300]})

    if not cfg.get("ENABLED", False):
        _log("[通知] 总开关关闭，跳过通知")
        return results

    contacts = contacts or []
    main = contacts[0] if contacts else {}
    is_sos = (event_type == "sos")
    ctx = {
        "address": address or "未填写",
        "name": main.get("name", "") or "被看护人",
        "time": event_time or time.strftime("%Y-%m-%d %H:%M:%S"),
        # 主题/标题按事件类型区分，家属一眼看出是「系统判定」还是「老人主动求助」
        "kind": "紧急求助" if is_sos else "跌倒告警",
    }
    if is_sos:
        text = ("【紧急求助】%s 于 %s 主动按下求助按键（手动求助），地点：%s。"
                "请立即联系确认。" % (ctx["name"], ctx["time"], ctx["address"]))
    else:
        text = ("【跌倒告警】%s 于 %s 由系统检测到跌倒，地点：%s。"
                "请尽快联系确认。" % (ctx["name"], ctx["time"], ctx["address"]))
    # 附上其他成员的手机号：家属收到邮件但赶不到现场时，可以直接电话联系
    text += phone_block(contacts)

    # 1) 控制台兜底（永远可用）
    if cfg.get("console", {}).get("enabled"):
        try:
            phones = [str(c.get("phone", "")).strip() for c in contacts if c.get("phone")]
            ok, detail = _send_console(phones or ["未填写号码"], ctx, text)
            _record("console", "、".join(phones), ok, detail)
        except Exception as e:
            _record("console", "", False, e)

    # 2) 邮件：所有填了邮箱的联系人，合成一封发出
    ec = cfg.get("email", {})
    if ec.get("enabled"):
        to_addrs = []
        for c in contacts:
            mail = str(c.get("email", "")).strip()
            if mail and mail not in to_addrs:
                to_addrs.append(mail)
        if to_addrs:
            try:
                ok, detail = _send_email(ec, to_addrs, ctx, text)
                _record("email", "、".join(to_addrs), ok, detail)
            except Exception as e:
                _record("email", "、".join(to_addrs), False, e)
    # # 3) 短信（需资质，默认关闭）
    # sms = cfg.get("sms", {})
    # phones = [str(main.get("phone", "")).strip()] if main.get("phone") else []
    # if sms.get("enabled") and sms.get("secret_id") and phones:
    #     try:
    #         ok, detail = _send_sms(sms, phones, ctx)
    #         _record("sms", "、".join(phones), ok, detail, main.get("name", ""))
    #     except Exception as e:
    #         _record("sms", "、".join(phones), False, e, main.get("name", ""))

    # # 4) 语音电话（需资质，默认关闭）
    # vc = cfg.get("voice", {})
    # if vc.get("enabled") and vc.get("secret_id") and phones:
    #     try:
    #         ok, detail = _send_voice(vc, phones, ctx)
    #         _record("voice", "、".join(phones), ok, detail, main.get("name", ""))
    #     except Exception as e:
    #         _record("voice", "、".join(phones), False, e, main.get("name", ""))

    for r in results:
        _log("[通知] %s → %s : %s (%s)" % (
            r["channel"], r["target"] or "-",
            "成功" if r["ok"] else "失败", str(r["detail"])[:120]))
    return results


def _diagnose_email_error(detail):
    """把常见 SMTP 报错翻译成人话"""
    d = str(detail)
    if "535" in d or "authentication failed" in d.lower() or "Login fail" in d:
        return ("授权码不对：user 要填完整邮箱地址，password 要填 16 位授权码，"
                "不是 QQ 登录密码；也可能是该邮箱没开启 SMTP 服务")
    if "unexpectedly closed" in d or "SMTPServerDisconnected" in d:
        return ("邮箱服务商主动断开连接，通常是风控/限流：短时间反复连接会被临时限制。")
    if "timed out" in d.lower() or "timeout" in d.lower():
        return ("连接超时：是用了 25 端口（腾讯云默认封禁出站 25），"
                "改成 smtp_port = 465 且 use_ssl = True")
    if "getaddrinfo" in d or "Name or service not known" in d:
        return "smtp_host 写错了，QQ 邮箱应为 smtp.qq.com"
    if "Sender address rejected" in d or "550" in d:
        return "发件邮箱被拒：user 必须和授权码所属的邮箱一致"
    if "未配置" in d or "没有收件人" in d:
        return "配置不完整：检查 email 段的 enabled / user / password"
    return ""


def test_email(to_addr):
    """邮件通道自检：单独发一封测试邮件，不触发跌倒流程"""
    ec = CONFIG.get("email", {})
    print("=" * 56)
    print(" 邮件通道自检")
    print("=" * 56)
    print(" SMTP 服务 : %s:%s (SSL=%s)" % (
        ec.get("smtp_host"), ec.get("smtp_port"), ec.get("use_ssl")))
    print(" 发件邮箱  : %s" % (ec.get("user") or "(未填)"))
    print(" 授权码    : %s" % ("已填 %d 位" % len(ec.get("password") or "")
                              if ec.get("password") else "(未填)"))
    print(" 收件邮箱  : %s" % to_addr)
    print("-" * 56)

    if not ec.get("enabled"):
        print("✗ email.enabled 还是 False，请先改成 True")
        return False

    ctx = {"address": "这是自检邮件，不是真实告警",
           "name": "自检", "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    text = ("这是一封来自「跌倒检测与紧急求助系统」的自检邮件。\n\n"
            "收到它说明 notify.py 的邮件通道已配置正确：\n"
            "  发件邮箱：%s\n"
            "  发送时间：%s\n\n"
            "接下来在网页「紧急联系人」里填上要收告警的邮箱，"
            "设备触发跌倒时就会自动发送告警邮件。" % (
                ec.get("user"), ctx["time"]))
    ok, detail = _send_email(ec, [to_addr], ctx, text)
    print("结果      : %s" % ("✅ 成功，请查看收件箱（也可能在垃圾箱）" if ok else "✗ 失败"))
    if not ok:
        print("原始报错  : %s" % detail)
        hint = _diagnose_email_error(detail)
        if hint:
            print("可能原因  : %s" % hint)
    print("=" * 56)
    return ok


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] in ("--test-email", "test-email"):
        target = sys.argv[2] if len(sys.argv) > 2 else CONFIG["email"].get("user", "")
        sys.exit(0 if test_email(target) else 1)

    # 默认自测：邮件没配时只会走 console，不产生真实费用
    print(notify_fall(
        [{"name": "曹佳敏", "phone": "13800138000", "email": ""}],
        address="福建信息职业技术学院物联网2411",
        event_time="2026-01-01 12:00:00",
    ))
