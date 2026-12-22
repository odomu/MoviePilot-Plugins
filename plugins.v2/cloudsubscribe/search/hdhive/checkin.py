"""影巢两种接口共用的签到业务结果。"""


def checkin_status(payload, data, status_code, message, code=""):
    checked = data.get("checked_in")
    already = (
        data.get("already_checked_in") is True
        or str(code).upper() in {"ALREADY_CHECKED_IN", "CHECKIN_ALREADY_COMPLETED"}
        or any(text in message for text in ("已经签到", "今日已签到", "今天已签到", "今日已签过"))
    )
    if status_code >= 500 or any(text in message for text in ("未签到", "签到失败", "尚未签到")):
        return "签到失败"
    if already:
        return "签到状态未知" if checked is True else "今日已签到"
    if not 200 <= status_code < 300 or payload.get("success") is False or data.get("success") is False:
        return "签到失败"
    if checked is False:
        return "签到状态未知" if "签到成功" in message else "今日未签到"
    if checked is True or "签到成功" in message:
        return "签到成功"
    return "签到状态未知"
