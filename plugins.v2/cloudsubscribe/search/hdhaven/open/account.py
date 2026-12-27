"""HDHaven OpenAPI 账户与签到。"""

from typing import Any, Dict

from .errors import HDHavenOpenAPIError


class HDHavenOpenAPIAccountMixin:
    """账户信息、积分与签到接口。"""

    def _request(
            self,
            method: str,
            path: str,
            params: Any = None,
            body: Any = None,
            with_user_token: bool = True,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    def get_me(self) -> Dict[str, Any]:
        """读取当前授权用户账户信息，返回 data 字段。"""
        payload = self._request("GET", "/me")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise HDHavenOpenAPIError(
                "HDHaven OpenAPI 账户接口缺少 data 字段",
                code="OPENAPI_SCHEMA_CHANGED",
            )
        return data

    def get_account_info(self) -> Dict[str, Any]:
        """读取并归一化当前授权用户账户信息。"""
        data = self.get_me()
        raw_level = data.get("level")
        level_obj = raw_level if isinstance(raw_level, dict) else {}
        level_name = str(level_obj.get("name") or level_obj.get("key") or "")
        is_member = bool(data.get("is_member"))
        points = max(0, int(data.get("points") or 0))
        try:
            user_number = int(data.get("user_number") or 0)
        except (TypeError, ValueError):
            user_number = 0
        return {
            "id": data.get("id") or (user_number or None),
            "name": data.get("nickname") or "HDHaven 用户",
            "email": "",
            "avatar": data.get("avatar_url") or "",
            "points": points,
            "level": "VIP" if is_member else (level_name or "普通用户"),
            "level_name": level_name,
            "is_vip": is_member,
            "checkin_today": bool(data.get("checkin_today")),
            "last_checkin": data.get("last_checkin"),
            "user_number": user_number or data.get("user_number"),
            "api_daily_limit": data.get("api_daily_limit"),
            "status": "active",
        }

    def checkin(self, mode: str = "normal") -> Dict[str, Any]:
        """通过 HDHaven OpenAPI 完成每日签到，返回统一签到结果。"""
        is_gambler = str(mode or "normal").strip().lower() == "gambler"
        endpoint = "/checkin/gamble" if is_gambler else "/checkin"
        mode_text = "赌狗签到" if is_gambler else "普通签到"
        payload = self._request("POST", endpoint, body={})
        data = payload.get("data") if isinstance(payload, dict) else None
        data = data if isinstance(data, dict) else {}
        try:
            points_after = max(0, int(data.get("points") or 0))
        except (TypeError, ValueError):
            points_after = 0
        streak = data.get("checkin_streak")
        already_checked_in = bool(data.get("already_checked_in"))
        if already_checked_in:
            return {
                "success": True,
                "already_checked_in": True,
                "checked_in": False,
                "status": "今日已签到",
                "message": f"今日已{mode_text}，无需重复签到",
                "mode": "gambler" if is_gambler else "normal",
                "signin_points": 0,
                "points_change": 0,
                "points_before": points_after,
                "points_after": points_after,
                "signin_days": streak,
                "status_code": 200,
                "raw": payload,
            }
        try:
            earned = int(data.get("earned") or 0)
        except (TypeError, ValueError):
            earned = 0
        outcome = str(data.get("outcome") or "").strip()
        if earned < 0:
            message = (
                f"{mode_text}完成：{outcome}（积分 {earned}）"
                if outcome else f"{mode_text}完成，积分 {earned}"
            )
            status_text = f"{mode_text}完成"
        else:
            message = (
                f"{mode_text}成功：{outcome}（获得 {earned} 积分）"
                if outcome else f"{mode_text}成功，获得 {earned} 积分"
            )
            status_text = f"{mode_text}成功"
        return {
            "success": True,
            "already_checked_in": False,
            "checked_in": True,
            "status": status_text,
            "message": message,
            "mode": "gambler" if is_gambler else "normal",
            "signin_points": earned,
            "points_change": earned,
            "points_before": max(0, points_after - earned),
            "points_after": points_after,
            "signin_days": streak,
            "status_code": 200,
            "raw": payload,
        }
