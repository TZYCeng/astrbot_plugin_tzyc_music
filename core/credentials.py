"""凭据边界：配置只引用挂载文件，登录态只写认证加密后的字节。"""

import os
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile

from astrbot.api import logger
from cryptography.fernet import Fernet, InvalidToken

from .auth import Cookie, has_music_u

_MAX_COOKIE = 64 * 1024
_FORMAT = b"ncm:v1:"


def _read_file(path: Path, limit: int) -> bytes:
    if not path.is_absolute() or not path.is_file():
        raise ValueError("需要绝对路径和普通文件")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("凭据文件为空或过大")
    return data


def web_login(config) -> Cookie:
    # 不再将原配置的明文值带入运行时或随内置服务开关再次保存。
    if config.pop("ncm_web_cookie", None):
        logger.warning("[ncm_player] 已忽略旧网页凭据，请清理原配置并改用挂载文件")
    if not config.get("ncm_web_cookie_enabled") or not config.get(
        "ncm_web_enabled", True
    ):
        return Cookie()
    try:
        raw = _read_file(Path(config.get("ncm_web_cookie_file", "")), _MAX_COOKIE)
        cookie = Cookie(raw.decode("utf-8").strip())
        if has_music_u(cookie):
            return cookie
    except (OSError, ValueError, TypeError):
        pass
    logger.warning("[ncm_player] 网页账号凭据不可用，请检查挂载文件及权限")
    return Cookie()


class LoginStore:
    """密钥来自独立的 Secret 挂载；缺失时不生成本地密钥、不降级写明文。"""

    def __init__(self, path: Path, key_file: str):
        self.path = path
        self._cipher = None
        if key_file:
            try:
                key = _read_file(Path(key_file), 128).strip()
                if not re.fullmatch(rb"[A-Za-z0-9_-]{43}=", key):
                    raise ValueError("Invalid key format")
                self._cipher = Fernet(key)
            except (OSError, ValueError, TypeError):
                logger.warning("[ncm_player] 登录加密密钥不可用，本次登录仅保留在内存")

    @property
    def persistent(self) -> bool:
        return self._cipher is not None

    def load(self) -> Cookie:
        try:
            if not self.path.exists():
                return Cookie()
            if self._cipher and not self.path.is_symlink():
                data = _read_file(self.path, _MAX_COOKIE * 2)
                if data.startswith(_FORMAT):
                    raw = self._cipher.decrypt(data[len(_FORMAT) :])
                    cookie = Cookie(raw.decode("utf-8"))
                    if len(raw) <= _MAX_COOKIE and has_music_u(cookie):
                        return cookie
        except (OSError, ValueError, InvalidToken):
            pass
        logger.warning(
            "[ncm_player] 未加载本地登录态，请检查密钥；旧明文需退出并重新登录"
        )
        return Cookie()

    def commit(self, cookie: Cookie, current: Callable[[], bool]) -> bool:
        """调用方持锁；临时文件也只有密文，过期的登录不能替换旧文件。"""
        if self._cipher is None:
            return current()
        raw = cookie.as_header().encode("utf-8")
        if len(raw) > _MAX_COOKIE or not has_music_u(cookie):
            raise ValueError("登录凭据无效")
        sealed = _FORMAT + self._cipher.encrypt(raw)
        stream = NamedTemporaryFile(
            dir=self.path.parent, prefix="ncm_cookie_", suffix=".tmp", delete=False
        )
        tmp = Path(stream.name)
        try:
            with stream:
                stream.write(sealed)
            if not current():
                return False
            os.replace(tmp, self.path)
            return True
        finally:
            tmp.unlink(missing_ok=True)
