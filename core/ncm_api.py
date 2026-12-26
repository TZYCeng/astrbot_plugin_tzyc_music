"""网易云请求、独立账号快照及可继续迭代的多级音源链路。"""

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from astrbot.api import logger

from .auth import (
    AccountState,
    Cookie,
    LoginValue,
    has_music_u,
    membership_status,
    normalize_cookie,
    parse_cookie,
    response_cookie,
)
from .errors import ERROR_CODES, RequestError, ResponseError, SearchError, error_code
from .http import HttpClient, download_timeout, public_endpoint

# 音质档位 -> (显示名, 官方接口码率, ncm_api level)
QUALITY_LEVELS: dict[str, tuple[str, int, str]] = {
    "standard": ("标准 128k", 128000, "standard"),
    "higher": ("较高 192k", 192000, "higher"),
    "exhigh": ("极高 320k", 320000, "exhigh"),
    "lossless": ("无损 FLAC", 999000, "lossless"),
    "hires": ("高清臻音 Hi-Res", 999000, "hires"),
    "jymaster": ("超清母带", 999000, "jymaster"),
}
# 从用户选择的档位向下回退，不请求高于用户选择的档位。
LEVEL_FALLBACK = list(reversed(QUALITY_LEVELS))

# 配置值别名：中文档位名 / 旧版英文 key -> 内部 key
QUALITY_ALIASES: dict[str, str] = {
    "标准 128k": "standard",
    "较高 192k": "higher",
    "极高 320k": "exhigh",
    "无损 FLAC": "lossless",
    "高清臻音 Hi-Res": "hires",
    "超清母带": "jymaster",
    **{k: k for k in QUALITY_LEVELS},
}


def normalize_quality(value: str) -> str:
    """把配置里的音质值（中文档位名或旧版英文 key）归一化为内部 key"""
    return QUALITY_ALIASES.get(str(value).strip(), "exhigh")


@dataclass
class Song:
    id: int
    name: str
    artists: str
    album: str = ""
    duration: int = 0  # 毫秒
    pic_url: str = field(default="", repr=False)

    @property
    def duration_str(self) -> str:
        sec = max(0, self.duration // 1000)
        return f"{sec // 60:02d}:{sec % 60:02d}"

    @property
    def page_url(self) -> str:
        return f"https://music.163.com/song?id={self.id}"


@dataclass
class PlayInfo:
    url: str = field(repr=False)
    br: int = 0  # 实际码率，0 表示未知
    size: int = 0  # 字节，0 表示未知
    ext: str = "mp3"
    level: str = ""  # 音质档位 key，空表示未知来源
    source: str = ""  # 来源：ncm / web / meting / outer
    fee: int = 0  # 1=VIP 歌曲 4=付费专辑，0/8=免费（用于卡片 VIP 标记）
    service: str = ""
    credential: str = ""
    account_uid: str = ""
    authenticated: bool = False
    fallback_reason: str = ""

    @property
    def source_label(self) -> str:
        if self.source == "ncm":
            account = "网页 Cookie" if self.credential == "web" else "API 账号"
            return f"{_service_label(self.service)} / {account}"
        return {"web": "官方网页", "meting": "Meting 镜像", "outer": "官方外链"}.get(
            self.source, "音源"
        )

    @property
    def is_vip_song(self) -> bool:
        return self.fee in (1, 4)

    @property
    def size_mb(self) -> float:
        return self.size / 1024 / 1024 if self.size else 0.0

    @property
    def quality_str(self) -> str:
        if self.level in QUALITY_LEVELS:
            return QUALITY_LEVELS[self.level][0]
        if self.source == "meting":
            return "Meting 镜像"
        if self.source == "outer":
            return "官方外链"
        if self.ext == "flac":
            return "无损"
        if self.br > 0:
            return f"{self.br // 1000}kbps"
        return "在线"


# 诊断和回退摘要可能直接显示在聊天中，不能把服务地址或原始异常当作标签。
def _service_label(name: str) -> str:
    return name if name in _SERVICE_NAMES else "API"


_SERVICE_NAMES = {"内置 API", "外部 API", "内置", "外部", "官方网页", "API"}
_TRACE_SOURCES = {"音源", "官方网页", "Meting 镜像", "官方外链"} | {
    name + suffix
    for name in _SERVICE_NAMES
    for suffix in ("", "/api", "/web", " / API 账号", " / 网页 Cookie")
}
_TRACE_REASONS = {
    "仅试听",
    "无可用音频",
    "下载失败",
    "下载或音频探测失败",
    "没有可用音源",
} | {f"{action}({code})" for action in ("请求失败", "获取失败") for code in ERROR_CODES}


@dataclass
class PlaybackTrace:
    """每次点歌独有；迭代器暂停下载时不会被其他点歌请求覆盖。"""

    failures: list[str] = field(default_factory=list)
    trial: bool = False
    fee: int = 0
    last_code: str = ""

    def record_error(self, source: str, exc: BaseException):
        self.last_code = error_code(exc)
        self.record(source, f"请求失败({self.last_code})")

    def record(self, source: str, reason: str):
        if source not in _TRACE_SOURCES:
            source = "音源"
        if reason not in _TRACE_REASONS:
            reason = "请求失败(unknown)"
        message = f"{source}: {reason}"
        if message not in self.failures:
            self.failures.append(message)

    @property
    def summary(self) -> str:
        return "；".join(self.failures)


@dataclass
class Comment:
    content: str
    nickname: str
    liked_count: int = 0
    avatar_url: str = field(default="", repr=False)


_LRC_TAG = re.compile(r"\[[^\]]*\]")


class NetEaseAPI:
    SEARCH_URL = "https://music.163.com/api/search/get/web"
    DETAIL_URL = "https://music.163.com/api/song/detail/"
    PLAY_URL = "https://music.163.com/api/song/enhance/player/url"
    OUTER_URL = "https://music.163.com/song/media/outer/url"

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": "https://music.163.com/",
    }

    def __init__(
        self,
        proxy: str = "",
        ncm_api_base: str = "",
        meting_api: str = "",
        cookie: str | Cookie = "",
        web_cookie: str | Cookie = "",
        web_cookie_enabled: bool = False,
        web_enabled: bool = True,
        meting_enabled: bool = True,
        outer_enabled: bool = True,
        image_max_mb: int = 4,
    ):
        ncm_api_base = public_endpoint(ncm_api_base)
        meting_api = public_endpoint(meting_api, query=True)
        self.image_max_mb = image_max_mb
        self.api_sources = (
            [("外部 API", ncm_api_base.rstrip("/"))] if ncm_api_base else []
        )
        self.meting_api = meting_api or ""
        self.cookie = Cookie(cookie)
        self.web_cookie = Cookie(web_cookie if web_cookie_enabled else "")
        self.web_cookie_enabled = web_cookie_enabled
        self.web_enabled = web_enabled
        self.meting_enabled = meting_enabled
        self.outer_enabled = outer_enabled
        self.account = AccountState()
        self.web_account = AccountState()
        self._generation = 0
        self._probe_locks = {"api": asyncio.Lock(), "web": asyncio.Lock()}
        self.http = HttpClient(proxy=proxy, headers=self.HEADERS)

    @property
    def session(self):
        return self.http.session

    @property
    def proxy(self):
        return self.http.proxy

    @proxy.setter
    def proxy(self, value):
        self.http.proxy = public_endpoint(value) or None

    async def close(self):
        await self.http.close()

    @property
    def ncm_api_base(self) -> str:
        return self.api_sources[0][1] if self.api_sources else ""

    def set_api_sources(self, sources: list[tuple[str, str]]):
        """服务切换使旧复核失效；各播放请求仍持有自己的服务/凭据快照。"""
        self.api_sources = list(
            dict.fromkeys(
                (name, public_endpoint(url).rstrip("/")) for name, url in sources if url
            )
        )
        self._generation += 1
        self.account = AccountState()
        self.web_account = AccountState()

    def _embedded_revoked(self, service: str, base: str) -> bool:
        # 子进程退出后同一端口可能被其他进程接管，旧快照不得继续发送凭据。
        return service == "内置 API" and (service, base) not in self.api_sources

    def set_cookie(self, cookie: str | Cookie):
        self.cookie = Cookie(cookie)
        self._generation += 1
        self.account = AccountState()

    def adopt_login(self, candidate: "NetEaseAPI"):
        self.set_cookie(candidate.cookie)
        self.account = candidate.account

    def _proxy_for(self, url: str):
        """本机 API 不经过用户为公网网易云配置的 HTTP 代理。"""
        return self.http.proxy_for(url)

    def _auth_headers(self, cookie: str | Cookie | None = None) -> dict:
        h = dict(self.HEADERS)
        value = self.cookie if cookie is None else cookie
        h["Cookie"] = normalize_cookie(value)
        # 上游 apicache 仅认专用 bypass 头；普通 no-cache 只供中间代理参考。
        h["X-Apicache-Bypass"] = "true"
        h["Cache-Control"] = "no-cache"
        h["Pragma"] = "no-cache"
        return h

    async def _api_response(
        self, path: str, *, base: str = "", cookie: str | Cookie | None = None, **params
    ) -> tuple[dict, list[str]]:
        """凭据在 POST 对象中传递；URL 仅放随机缓存键，避免凭据进入访问日志。"""
        value = self.cookie if cookie is None else cookie
        async with self.http.request(
            "POST",
            f"{base or self.ncm_api_base}{path}",
            json={
                **{
                    name: item.reveal() if isinstance(item, LoginValue) else item
                    for name, item in params.items()
                },
                "cookie": parse_cookie(value),
            },
            params={"timestamp": self._ts(), "_ncm_nonce": uuid.uuid4().hex},
            headers=self._auth_headers(value),
            allow_redirects=False,
        ) as resp:
            result = await self.http.read_json(resp)
            if not isinstance(result, dict):
                raise ResponseError("API 未返回 JSON 对象")
            return result, resp.headers.getall("Set-Cookie", [])

    async def _api_request(
        self, path: str, *, base: str = "", cookie: str | Cookie | None = None, **params
    ):
        result, _ = await self._api_response(path, base=base, cookie=cookie, **params)
        return result

    async def service_version(self, base: str) -> str:
        """只展示经校验的服务版本；不发送当前账号或回显上游任意文本。"""
        result = await self._api_request(
            "/inner/version", base=base.rstrip("/"), cookie=""
        )
        data = result.get("data")
        version = data.get("version") if isinstance(data, dict) else None
        if (
            result.get("code", 200) not in (200, "200")
            or not isinstance(version, str)
            or not re.fullmatch(r"v?[0-9]{1,5}(?:\.[0-9]{1,5}){2}", version)
        ):
            raise ResponseError("服务版本无效")
        return version

    async def _get(
        self, url: str, auth: bool = False, cookie: str | Cookie | None = None, **kwargs
    ):
        return await self.http.json(
            "GET",
            url,
            headers=self._auth_headers(cookie) if auth else None,
            allow_redirects=not auth,
            **kwargs,
        )

    # ---------- 搜索 / 详情 ----------

    async def search(self, keyword: str, limit: int = 5) -> list[Song]:
        """搜索歌曲，并批量补全封面、专辑信息。

        空歌曲列表是正常的“无结果”；HTTP、业务码和响应结构错误统一抛出
        ``SearchError``，避免调用层把上游故障误报成没有这首歌。
        """
        try:
            result = await self.http.json(
                "POST",
                self.SEARCH_URL,
                data={"s": keyword, "type": 1, "limit": limit, "offset": 0},
                allow_redirects=False,
            )
        except Exception as exc:
            raise SearchError("搜索请求失败", code=error_code(exc)) from None

        if not isinstance(result, dict):
            raise SearchError("搜索响应格式错误")
        code = result.get("code")
        if code is not None:
            try:
                code_value = int(code)
            except (OverflowError, TypeError, ValueError):
                raise SearchError("搜索响应业务码无效") from None
            if not 100 <= code_value <= 999:
                raise SearchError("搜索响应业务码无效")
            if code_value != 200:
                raise SearchError(f"搜索接口返回业务错误(code={code_value})")
        result_data = result.get("result")
        if not isinstance(result_data, dict):
            raise SearchError("搜索响应缺少歌曲列表")
        if "songs" not in result_data:
            song_count = result_data.get("songCount")
            if isinstance(song_count, int) and song_count == 0:
                return []
            raise SearchError("搜索响应缺少歌曲列表")
        raw_songs = result_data["songs"]
        if not isinstance(raw_songs, list):
            raise SearchError("搜索响应歌曲列表格式错误")
        songs = []
        for raw in raw_songs[:limit]:
            if not isinstance(raw, dict) or not isinstance(raw.get("id"), int):
                raise SearchError("搜索响应歌曲条目格式错误")
            artists = raw.get("artists", [])
            if not isinstance(artists, list):
                raise SearchError("搜索响应歌手字段格式错误")
            songs.append(
                Song(
                    id=raw["id"],
                    name=str(raw.get("name") or "未知歌曲"),
                    artists="、".join(
                        str(artist.get("name") or "")
                        for artist in artists
                        if isinstance(artist, dict)
                    ),
                    album=(raw.get("album") or {}).get("name", "")
                    if isinstance(raw.get("album") or {}, dict)
                    else "",
                    duration=raw.get("duration", 0)
                    if isinstance(raw.get("duration", 0), int)
                    else 0,
                )
            )
        if not songs:
            return []

        # 批量取封面
        try:
            ids = ",".join(str(s.id) for s in songs)
            detail = await self._get(self.DETAIL_URL, params={"ids": f"[{ids}]"})
            pic_map = {
                d["id"]: (d.get("album") or {}).get("picUrl", "")
                for d in detail.get("songs", [])
                if isinstance(d, dict) and isinstance(d.get("id"), int)
            }
            for s in songs:
                s.pic_url = pic_map.get(s.id, "")
        except Exception as e:
            logger.warning(
                f"[ncm_player] 获取封面失败，将使用无封面渲染: {error_code(e)}"
            )
        return songs

    # ---------- 播放地址 ----------

    @staticmethod
    def _is_trial(d: dict) -> bool:
        """上游可能返回 null 或字符串 'null'，只有实质试听信息才拒绝。"""
        value = d.get("freeTrialInfo")
        if isinstance(value, str):
            if value.strip().lower() in ("", "null", "none", "false", "0"):
                return False
            try:
                value = json.loads(value)
            except ValueError:
                return True
        return bool(value)

    async def get_play_info(self, song_id: int, quality: str) -> PlayInfo | None:
        """兼容仅需链接的调用；下载调用应使用 iter_play_info 继续回退。"""
        async for info in self.iter_play_info(song_id, quality):
            return info
        return None

    @staticmethod
    def _play_info(
        data: dict, source: str, trace: PlaybackTrace, **kwargs
    ) -> PlayInfo | None:
        label = kwargs.get("service") or {"web": "官方网页"}.get(source, source)
        if kwargs.get("service") and kwargs.get("credential"):
            label += f"/{kwargs['credential']}"
        trace.fee = int(data.get("fee") or trace.fee)
        if NetEaseAPI._is_trial(data):
            trace.trial = True
            trace.record(label, "仅试听")
            return None
        url = data.get("url")
        if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https"):
            trace.record(label, "无可用音频")
            return None
        ext = str(data.get("type") or "mp3").lower()
        # 音频类型来自服务响应，只允许文件扩展名，不能进入任意路径。
        if ext not in ("mp3", "flac", "m4a", "aac", "ogg", "wav"):
            ext = "mp3"
        return PlayInfo(
            url=url,
            br=int(data.get("br") or 0),
            size=int(data.get("size") or 0),
            ext=ext,
            level=str(data.get("level") or ""),
            source=source,
            fee=trace.fee,
            fallback_reason=trace.summary,
            **kwargs,
        )

    async def iter_play_info(
        self, song_id: int, quality: str, trace: PlaybackTrace | None = None
    ):
        """API 账号(内→外) → 网页 Cookie(内→外→直连) → 镜像 → 外链。

        每次 yield 后调用方可下载/探测；失败后继续迭代，避免取得坏链接就结束回退。
        Cookie 和服务列表在首次请求前快照，切换账号不会在一首歌中混用凭据。
        """
        trace = trace if trace is not None else PlaybackTrace()
        sources = tuple(self.api_sources)
        cookie, web_cookie = self.cookie, self.web_cookie
        generation = self._generation
        quality = normalize_quality(quality)
        levels = LEVEL_FALLBACK[LEVEL_FALLBACK.index(quality) :]
        seen = set()
        credentials = [("api", cookie)]
        if self.web_enabled and self.web_cookie_enabled and has_music_u(web_cookie):
            credentials.append(("web", web_cookie))

        for credential, value in credentials:
            if value and generation == self._generation:
                await self.probe_login(credential=credential)
            account = self.web_account if credential == "web" else self.account
            if generation != self._generation:
                account = AccountState()
            for service, base in sources:
                label = f"{service}/{credential}"
                for level in levels:
                    if self._embedded_revoked(service, base):
                        break
                    try:
                        result = await self._api_request(
                            "/song/url/v1",
                            base=base,
                            cookie=value,
                            id=song_id,
                            level=level,
                        )
                        data = (result.get("data") or [{}])[0]
                        info = self._play_info(
                            data,
                            "ncm",
                            trace,
                            service=service,
                            credential=credential,
                            account_uid=account.uid,
                            authenticated=account.login_valid is True,
                        )
                    except Exception as exc:
                        trace.record_error(label, exc)
                        # 网络/服务错误不因换音质而恢复，直接切换服务。
                        break
                    if info and info.url not in seen:
                        seen.add(info.url)
                        yield info

        if self.web_enabled:
            value = web_cookie if self.web_cookie_enabled else ""
            account = (
                self.web_account if generation == self._generation else AccountState()
            )
            for br in dict.fromkeys(QUALITY_LEVELS[level][1] for level in levels):
                try:
                    result = await self._get(
                        self.PLAY_URL,
                        auth=True,
                        cookie=value,
                        params={
                            "ids": f"[{song_id}]",
                            "br": br,
                            "timestamp": self._ts(),
                        },
                    )
                    data = (result.get("data") or [{}])[0]
                    info = self._play_info(
                        data,
                        "web",
                        trace,
                        credential="web" if value else "",
                        account_uid=account.uid,
                        authenticated=account.login_valid is True,
                    )
                except Exception as exc:
                    trace.record_error("官方网页", exc)
                    break
                if info and info.url not in seen:
                    seen.add(info.url)
                    yield info

        if self.meting_enabled and self.meting_api:
            sep = "&" if "?" in self.meting_api else "?"
            yield PlayInfo(
                url=f"{self.meting_api}{sep}server=netease&type=url&id={song_id}",
                source="meting",
                fee=trace.fee,
                fallback_reason=trace.summary,
            )
        if self.outer_enabled:
            yield PlayInfo(
                url=f"{self.OUTER_URL}?id={song_id}.mp3",
                source="outer",
                fee=trace.fee,
                fallback_reason=trace.summary,
            )

    # ---------- 热评 / 歌词 ----------

    async def fetch_comment(self, song_id: int) -> Comment | None:
        """取一条最热门评论"""
        try:
            result = await self._get(
                f"https://music.163.com/api/v1/resource/comments/R_SO_4_{song_id}",
                params={"limit": 5},
            )
            hot = result.get("hotComments") or []
            if not hot:
                return None
            c = max(hot, key=lambda x: x.get("likedCount", 0))
            user = c.get("user") or {}
            return Comment(
                content=c.get("content", "").strip(),
                nickname=user.get("nickname", "网易云用户"),
                liked_count=c.get("likedCount", 0),
                avatar_url=user.get("avatarUrl", ""),
            )
        except Exception as e:
            logger.warning(f"[ncm_player] 获取热评失败: {error_code(e)}")
            return None

    async def fetch_lyric(self, song_id: int) -> list[str] | None:
        """取整首歌词，去除时间轴标签，返回行列表。纯音乐/无歌词返回 None"""
        try:
            result = await self._get(
                "https://music.163.com/api/song/lyric",
                params={"id": song_id, "lv": 1, "kv": 1, "tv": -1},
            )
            if result.get("nolyric") or result.get("uncollected"):
                return None
            lrc = (result.get("lrc") or {}).get("lyric") or ""
            lines = []
            for raw in lrc.splitlines():
                text = _LRC_TAG.sub("", raw).strip()
                if text:
                    lines.append(text)
            return lines or None
        except Exception as e:
            logger.warning(f"[ncm_player] 获取歌词失败: {error_code(e)}")
            return None

    # ---------- 二维码登录（依赖 NeteaseCloudMusicApi 服务） ----------

    @staticmethod
    def _ts() -> int:
        """毫秒时间戳。服务端 apicache 以完整 URL 为缓存键，
        旧版固定 timestamp=0 会导致扫码状态被缓存，迟迟查不到登录成功"""
        return int(time.time() * 1000)

    async def qr_key(self, base: str = "") -> LoginValue:
        result = await self._api_request("/login/qr/key", base=base, cookie="")
        return LoginValue((result.get("data") or {})["unikey"])

    async def qr_create(self, key: LoginValue | str, base: str = "") -> LoginValue:
        """返回仅供向管理员发送的二维码。"""
        result = await self._api_request(
            "/login/qr/create", base=base, cookie="", key=LoginValue(key), qrimg="true"
        )
        return LoginValue((result.get("data") or {})["qrimg"])

    async def qr_check(
        self, key: LoginValue | str, base: str = ""
    ) -> tuple[int, Cookie]:
        """轮询扫码状态。返回 (code, cookie)。800 过期 801 等待 802 待确认 803 成功。

        只在 803 时提取新 Cookie；响应体优先，补充 Set-Cookie 中缺少的字段，
        避免登录成功却拿到空 cookie（表现为重启/刷新后"掉登录"）。
        """
        result, cookies = await self._api_response(
            "/login/qr/check", base=base, cookie="", key=LoginValue(key)
        )
        try:
            code = int(result.get("code", 0))
        except (ValueError, TypeError, OverflowError):
            raise ResponseError("扫码状态无效") from None
        if code != 803:
            return code, Cookie()
        return code, response_cookie(result.get("cookie", ""), cookies)

    async def send_captcha(
        self, phone: LoginValue | str, countrycode: str = "86", base: str = ""
    ) -> None:
        """发送短信；请求和异常中的敏感参数不得进入日志或聊天。"""
        try:
            result = await self._api_request(
                "/captcha/sent",
                base=base,
                cookie="",
                phone=LoginValue(phone),
                ctcode=countrycode,
            )
            if result.get("code") != 200:
                raise ValueError(
                    "验证码发送未成功；可能受到风控，请稍后在官方客户端确认"
                )
        except Exception as exc:
            raise ResponseError(
                "验证码发送失败或受到风控；请检查服务或稍后在官方客户端确认",
                code=error_code(exc),
            ) from None

    async def login_cellphone(
        self,
        phone: LoginValue | str,
        captcha: LoginValue | str,
        countrycode: str = "86",
        base: str = "",
    ) -> Cookie:
        """返回新的认证 Cookie；仅采用本次响应，不使用已有会话 Cookie。"""
        try:
            result, cookies = await self._api_response(
                "/login/cellphone",
                base=base,
                cookie="",
                phone=LoginValue(phone),
                countrycode=countrycode,
                captcha=LoginValue(captcha),
            )
            if result.get("code") != 200:
                raise ValueError("验证码登录未成功")
            cookie = response_cookie(result.get("cookie", ""), cookies)
            if not has_music_u(cookie):
                raise ValueError("服务未返回可用的新认证 Cookie")
            return cookie
        except Exception as exc:
            raise ResponseError(
                "验证码登录请求失败或受到风控；请检查服务或稍后重试",
                code=error_code(exc),
            ) from None

    # 登录态复核防抖间隔（秒）：避免每首 VIP 歌都重复打 /login/status
    LOGIN_CHECK_INTERVAL = 60

    async def _probe_account(
        self, cookie: str | Cookie, service: str, base: str
    ) -> AccountState:
        async def request(path: str, direct: str, **params):
            if self._embedded_revoked(service, base):
                raise RequestError("内置服务已撤销")
            if base:
                return await self._api_request(path, base=base, cookie=cookie, **params)
            return await self._get(
                f"https://music.163.com{direct}",
                auth=True,
                cookie=cookie,
                params={**params, "timestamp": self._ts()},
            )

        result = await request("/login/status", "/api/nuser/account/get")
        data = result.get("data") or result
        account, profile = data.get("account") or {}, data.get("profile") or {}
        reason = ""
        code = data.get("code", result.get("code", 200))
        uid = str(account.get("id") or "")
        profile_uid = str(profile.get("userId") or profile.get("id") or "")
        if int(code) != 200:
            # 风控/服务错误不是 cookie 已过期的直接证据。
            if int(code) not in (301, 401):
                raise ResponseError("账号接口未返回成功状态")
            reason = "bad_code"
        elif account.get("anonimous") or account.get("anonymous"):
            reason = "guest"
        elif "account" in data and data["account"] is None:
            reason = "no_account"
        elif not uid:
            # account: null 明确表示未登录；缺失或残缺的账号对象不是拒绝凭据。
            raise ValueError("账号接口缺少账号状态")
        elif profile_uid and uid != profile_uid:
            reason = "mismatch"
        if reason:
            return AccountState(
                login_valid=False,
                reason=reason,
                service=service,
                checked_at=time.monotonic(),
            )

        profiles = [account, profile]
        membership, error = {}, ""
        try:
            membership = await request(
                "/vip/info",
                "/api/music-vip-membership/front/vip/info",
                uid=uid,
                userId=uid,
            )
            if membership.get("code") != 200:
                error = "会员接口未返回成功状态"
            member_uid = str((membership.get("data") or {}).get("userId") or "")
            if member_uid and member_uid != uid:
                membership = {}
                error = "会员接口 UID 不一致"
        except Exception as exc:
            membership = {}
            error = f"会员查询失败({error_code(exc)})"
        vip, label = membership_status(membership, profiles)
        if vip is None and base:
            try:
                detail = await request("/user/detail", "", uid=uid)
                p = detail.get("profile") or {}
                if detail.get("code") == 200 and str(p.get("userId") or "") == uid:
                    profiles.append(p)
                    vip, label = membership_status(membership, profiles)
            except Exception:
                pass
        return AccountState(
            login_valid=True,
            vip=vip,
            membership=label,
            uid=profile_uid or uid,
            nickname=str(profile.get("nickname") or ""),
            user_name=str(account.get("userName") or ""),
            error=error,
            service=service,
            checked_at=time.monotonic(),
        )

    async def probe_login(self, force: bool = False, credential: str = "api") -> bool:
        """防抖复核；只有快照代数仍一致才能发布结果，旧请求不能覆盖新登录。"""
        attr = "web_account" if credential == "web" else "account"
        async with self._probe_locks[credential]:
            previous = getattr(self, attr)
            if (
                not force
                and time.monotonic() - previous.checked_at < self.LOGIN_CHECK_INTERVAL
            ):
                return previous.login_valid is True
            generation = self._generation
            cookie = self.web_cookie if credential == "web" else self.cookie
            if not has_music_u(cookie):
                setattr(
                    self,
                    attr,
                    AccountState(
                        login_valid=False,
                        reason="no_credential",
                        checked_at=time.monotonic(),
                    ),
                )
                return False
            sources = tuple(self.api_sources) or (("官方网页", ""),)
            checked, errors, rejected = [], [], []
            for service, base in sources:
                service = _service_label(service)
                try:
                    state = await self._probe_account(cookie, service, base)
                    checked.append(state)
                    if state.login_valid:
                        break
                    if state.login_valid is False:
                        rejected.append(state)
                except Exception as exc:
                    category = error_code(exc)
                    # 保留旧版状态文本中的固定 HTTP 错误标记，不输出动态类名。
                    if category == "http":
                        category = "http (ClientResponseError)"
                    errors.append(f"{service}: {category}")
            if generation != self._generation:
                return False
            valid = next((state for state in checked if state.login_valid), None)
            if valid:
                state = valid
            elif rejected:
                # 明确的 301/401、游客或 UID 冲突不能被另一服务的网络错误
                # 掩盖；只有“全部服务不可达”才沿用上次成功快照。
                state = rejected[-1]
                if errors:
                    state = replace(
                        state,
                        error="明确拒绝；其他服务不可达(" + "; ".join(errors) + ")",
                    )
            elif errors:
                # 网络异常不是凭据失效证据。保留旧身份，但以 reason=stale
                # 标记诊断结果过期，避免把旧快照误当作本次成功复核。
                state = replace(
                    previous,
                    reason="stale",
                    error="复核暂不可用；沿用上次状态(" + "; ".join(errors) + ")",
                    checked_at=time.monotonic(),
                )
            else:
                state = checked[-1]
            setattr(self, attr, state)
            return state.login_valid is True

    async def check_login(self) -> bool:
        """校验当前 cookie 是否仍有效（用于启动时提示登录状态）"""
        return await self.probe_login(force=True)

    # ---------- 下载 ----------

    async def check_audio_url(self, url: str) -> bool:
        """URL 发送模式只读少量响应，不在本机下载整首音频。"""
        try:
            async with self.http.request(
                "GET", url, headers={"Range": "bytes=0-1023"}, timeout=15
            ) as resp:
                self._check_audio_type(resp)
                sample = await self.http.read_sample(resp, 1024)
                if self._looks_like_error_body(sample):
                    raise ValueError("音频响应正文是错误页")
                return bool(sample)
        except Exception:
            return False

    @staticmethod
    def _looks_like_error_body(sample: bytes) -> bool:
        """识别明显的 HTML/JSON/文本错误页，不误伤普通音频测试样本。"""
        stripped = sample.lstrip()
        lowered = stripped[:256].lower()
        if not stripped:
            return False
        if lowered.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
            return True
        if lowered[:1] in (b"{", b"["):
            try:
                json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            else:
                return True
        if b"\x00" not in stripped[:256] and lowered.startswith(
            (
                b"error",
                b"not found",
                b"unauthorized",
                b"forbidden",
                b"bad gateway",
                b"service unavailable",
            )
        ):
            return True
        return False

    @staticmethod
    def _check_audio_type(resp):
        ctype = (resp.content_type or "").lower()
        if not (ctype.startswith("audio/") or ctype == "application/octet-stream"):
            raise ResponseError("返回的不是音频", code="mime")

    async def fetch_bytes(self, url: str, timeout: int = 10) -> bytes | None:
        """按解压后实收字节限制封面和头像；缺图或请求失败交给渲染层降级。"""
        if not isinstance(url, str) or not url.strip():
            return None
        try:
            async with self.http.request("GET", url, timeout=timeout) as resp:
                if not resp.content_type.lower().startswith("image/"):
                    raise ResponseError("返回的不是图片", code="mime")
                image = await self.http.read_bytes(
                    resp, limit=self.image_max_mb * 1024 * 1024
                )
                if not image:
                    raise ResponseError("图片响应为空", code="incomplete")
                return image
        except Exception as exc:
            logger.warning(f"[ncm_player] 下载图片失败: {error_code(exc)}")
            return None

    async def download(self, url: str, dest: str, max_mb: float, timeout: int) -> int:
        """流式下载音频到本地，超限即中止，失败自动重试一次。返回实际字节数。

        timeout 语义为「停滞超时」（sock_read）：只要数据持续到达就不判超时，
        避免旧版 total 总超时把网速慢但正常下载的大文件（无损/母带）掐死。
        """
        limit = int(max_mb * 1024 * 1024)
        last_err: Exception | None = None
        for attempt in range(2):
            written = 0
            try:
                async with self.http.request(
                    "GET", url, timeout=download_timeout(timeout)
                ) as resp:
                    self._check_audio_type(resp)
                    chunks = self.http.iter_bytes(resp, limit=limit, require_full=True)
                    first = await anext(chunks, b"")
                    if not first:
                        raise ResponseError("音频响应为空", code="incomplete")
                    if self._looks_like_error_body(first[:4096]):
                        raise ResponseError("音频响应正文是错误页", code="mime")
                    with open(dest, "wb") as f:
                        written = len(first)
                        f.write(first)
                        async for chunk in chunks:
                            written += len(chunk)
                            f.write(chunk)
                return written
            except Exception as e:
                last_err = e
                if attempt == 0:
                    logger.warning(
                        f"[ncm_player] 下载失败，3 秒后重试: {error_code(e)}"
                    )
                    await asyncio.sleep(3)
        raise last_err
