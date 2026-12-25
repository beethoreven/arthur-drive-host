"""阿舍雲服務的規則：清醒時段、空間上限、權限與各種門檻。

只放純計算，不碰磁碟、網路與 Windows API，可以單獨測試。會被服務、
管理指令、阿舍雲管理共同參考的數字（例如空間上限的範圍）只寫在這裡
一處，其他地方一律從這裡讀（阿舍雲管理向服務問範圍來畫設定畫面）。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

# 跟 Windows 檔案總管顯示「GB」的算法相同（1024³），數字對照得起來。
GB = 1024**3
MB = 1024**2

QUOTA_MIN_GB = 100
QUOTA_MAX_GB = 1000
QUOTA_DEFAULT_GB = 500

# 硬碟本身剩下的空間低於這個值就拒絕上傳，免得把整顆硬碟塞滿。可以在阿舍雲管理裡改（見 SETTING_LIMITS）。
MIN_FREE_DISK_GB = 20
MIN_FREE_DISK_BYTES = MIN_FREE_DISK_GB * GB

TRASH_RETENTION_DAYS = 0
"""垃圾桶保留天數的預設：0＝不自動清（擁有者自己清）。仍然算進空間上限。"""
OLD_TRASH_RETENTION_DEFAULT = 30
"""0.2.0 以前的預設值。升級到資料庫版本 6 時，還是這個值的設定改成 0。"""
EVENT_RETENTION = dt.timedelta(days=90)
EVENT_MAX_ROWS = 1_000_000
"""活動紀錄最多留幾筆（大約 200 MB）：不到 EVENT_RETENTION 但超過這個數的，維護時從最舊的刪。
資料庫的備份也包含活動紀錄，沒有上限的話每一份備份都跟著變大。"""

# 別人（被分享的人）經過網頁上傳的單一檔案上限。你自己不受這個限制。
OTHERS_FILE_LIMIT_MB = 1024

# 阿舍雲管理裡可以調整的數字：(最小, 最大, 預設)。服務收到範圍外的值會拒絕。
SETTING_LIMITS: dict[str, tuple[int, int, int]] = {
    "quota_gb": (QUOTA_MIN_GB, QUOTA_MAX_GB, QUOTA_DEFAULT_GB),
    "min_free_disk_gb": (1, 1000, MIN_FREE_DISK_GB),
    "others_file_limit_mb": (1, 100 * 1024, OTHERS_FILE_LIMIT_MB),
    "trash_retention_days": (0, 3650, TRASH_RETENTION_DAYS),
    # 預設的埠號刻意放在 Windows 隨機分配的範圍（49152–65535）之外：那個範圍裡的埠，
    # 系統隨時會分給別的連線（包括服務自己的管理入口，它用 0 請系統挑），Hyper-V／WSL 也會整段保留，
    # 開機後偶爾就綁不上。
    "private_port": (1024, 65535, 47421),
    "public_port": (1024, 65535, 47422),
    "archive_limit_gb": (1, 100, 2),
}
SETTING_NAMES = {
    "quota_gb": "空間上限（GB）",
    "min_free_disk_gb": "硬碟至少要留的空間（GB）",
    "others_file_limit_mb": "別人上傳的單檔上限（MB）",
    "trash_retention_days": "垃圾桶保留天數（0＝不自動清）",
    "private_port": "私人入口的埠號",
    "public_port": "公開入口的埠號",
    "archive_limit_gb": "網頁打包下載的上限（GB，壓縮前）",
}

# 有傳輸在進行就撐住不睡。傳完之後再撐 TRANSFER_LINGER：程式與網頁常常一個檔案接一個傳，
# 中間的空檔也放手的話，每個檔案都會撐住、放手各一次（紀錄裡每個檔案多兩行）。
# 一段連續的傳輸（中間的空檔都比 TRANSFER_LINGER 短）最多撐 TRANSFER_HOLD_MAX，
# 免得一條卡住的連線、或一直有東西在傳，讓電腦永遠睡不著。
TRANSFER_LINGER = dt.timedelta(seconds=60)
TRANSFER_HOLD_MAX = dt.timedelta(hours=2)

# 雲端資料夾的備份不受 TRANSFER_HOLD_MAX 限制：第一次備份到慢的外接硬碟常常超過 2 小時。
# 改成看進度：備份每檢查或複製一個檔案就算有進度，有進度就一直撐；
# 超過 BACKUP_STALL 都沒有進度（硬碟卡住、某個檔案讀不動）才放手，電腦不會因為卡住的備份睡不著。
BACKUP_STALL = dt.timedelta(minutes=10)

# hello 裡告訴用戶端接下來幾天的時段（換算成 UTC，用戶端不需要時區資料）。
HELLO_SCHEDULE_DAYS = 14

DEFAULT_SCHEDULE: tuple[dict[str, str], ...] = ({"start": "09:00", "end": "24:00"},)

DEFAULT_PRIVATE_PORT = SETTING_LIMITS["private_port"][2]

# ---------------------------------------------------------------- 公開入口（網頁）

SESSION_IDLE_EXPIRY = dt.timedelta(days=90)
"""登入憑證閒置這麼久沒用才過期；每用一次就重新起算。"""
SESSION_MAX_AGE = dt.timedelta(days=180)
"""不論用得多勤，登入憑證發出這麼久之後一定過期（被偷走的憑證不能靠偶爾用一次永遠有效）。
網頁遇到 401 會請人重新登入並重送原本的請求，所以一年大約重新登入兩次。"""
SESSION_TOUCH_INTERVAL = dt.timedelta(hours=1)
"""「最後使用時間」最多每小時寫一次資料庫（過期是以 90 天計，一小時的誤差無關緊要）。"""
TICKET_TTL = dt.timedelta(seconds=60)
"""下載用的一次性票，發出後多久內有效。"""
ISSUED_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
"""服務發出的隨機字串（登入憑證去掉 ads_ 之後的部分、連結的隨機碼）的樣子：secrets.token_urlsafe(32)。"""


def looks_issued(text: str | None, prefix: str = "") -> bool:
    """看起來是不是服務發出的憑證或隨機碼（prefix＋43 個 base64url 字元）。不是的話一定查不到，
    不用查資料庫：亂送的憑證或連結碼不會每一個都打到資料庫（它們照樣算在沒登入的共用上限裡）。"""
    return bool(text) and text.startswith(prefix) and ISSUED_SECRET.fullmatch(text[len(prefix):]) is not None


RESUMABLE_IDLE = dt.timedelta(days=7)
"""續傳的上傳多久沒有送任何東西就清掉（收到一半的內容與預留的空間）。"""
RESUMABLE_EMPTY_IDLE = dt.timedelta(hours=24)
"""開了之後一個 byte 都沒送到的上傳，從開的時候算這麼久就清掉（不照 RESUMABLE_IDLE 留 7 天）：
開上傳就會預留整個大小，只開不送的話，預留會把空間占住。"""
RESUMABLE_PER_OWNER = 50
"""同一個人（同一個帳號、同一條連結）同時可以有幾個還沒傳完的上傳。"""
RESUMABLE_PENDING_FACTOR = 2
"""擁有者以外的人，還沒傳完的上傳宣告的大小加起來最多是「別人上傳的單檔上限」的幾倍。
開上傳就會預留整個大小：沒有這個上限的話，被分享可以編輯的人開很多個單檔上限大小的上傳、什麼都不送，
就能占住好幾十 GB 的空間，擁有者自己反而上傳不了。2 倍讓一個檔案在傳的同時，下一個也能先開好。"""
LINK_PUBLIC, LINK_SIGNED_IN = "public", "signed_in"
LINK_ACCESSES = (LINK_PUBLIC, LINK_SIGNED_IN)
"""連結的兩種：公開（不用登入，一定只能檢視）、不公開（拿到連結再用任何 Google 帳號登入，可以設檢視或編輯）。"""
LINK_DEFAULT_DAYS = 30
"""連結預設多久後到期。"""
LINK_OPEN_TOUCH = dt.timedelta(minutes=1)
"""連結的「最後被打開的時間」最多每分鐘寫一次。"""
LINK_QUOTA_MIN_BYTES = 10 * 1024**2
LINK_QUOTA_MAX_BYTES = 1000 * 1024**3
LINK_QUOTA_DEFAULT_BYTES = 1024**3
"""可以編輯的（不公開）連結一定要有資料夾的上限（任何 Google 帳號都能登入，不設上限就能把空間灌滿）：10 MB 到 1000 GB，預設 1 GB。"""
FOLDER_USAGE_TTL = dt.timedelta(seconds=60)
"""資料夾的用量算一次要整個走過資料夾：算好後這麼久之內直接用（經過阿舍雲的上傳即時加上去），
直接用檔案總管放進去的最晚這麼久之後算進來。"""

ANONYMOUS_PER_IP_PER_MINUTE = 120
"""公開入口上，沒帶有效登入憑證或連結的請求，每個訪客位址每分鐘最多處理幾個（超過回 429）。
位址取自 Funnel 加的 X-Forwarded-For（只在連線來自本機、也就是 Funnel 轉進來時才採用，取最右邊那一個）。"""
ANONYMOUS_PER_MINUTE = 600
"""沒帶有效登入憑證或連結的請求，全部位址加起來每分鐘最多幾個：保護磁碟寫入（被拒絕的請求會寫活動紀錄）。
訪客位址偽造不了時，一個人用不完這個上限，別人照樣能用。"""
LINK_PER_MINUTE = 600
"""拿著有效連結的請求，每一條連結每分鐘最多處理幾個（超過回 429）。連結會被轉貼，不能讓拿到的人
一直送請求、讓服務一直讀磁碟、寫資料庫。網頁一次上傳一百個檔案大約兩三百個請求，一次用得完。"""
LOGIN_PER_IP_PER_MINUTE = 30
"""同一個訪客位址每分鐘最多送幾次登入（位址的取法同 ANONYMOUS_PER_IP_PER_MINUTE）。排在全域的上限前面：
一個位址一直送亂填的登入，只用得掉自己這份，用不完全域的上限，別人照樣登入得了（tells_check 2026-12-18）。
一個家裡共用一個位址，每分鐘登入幾次也遠低於這個數。"""
LOGIN_PER_MINUTE = 600
"""登入全部加起來每分鐘最多幾次：只是保護服務的安全網（驗 Google 憑證的簽章很便宜，公開憑證有快取）。
以前是 20，任何人每三秒送一次亂填的登入，就讓所有人都登入不了，所以放寬；之後又加了每個位址的上限
（LOGIN_PER_IP_PER_MINUTE），要很多個位址一起送才用得完。真正擋人的是下面「每個帳號」的上限
（帳號來自驗過的 Google 憑證，偽造不了）。"""
LOGIN_PER_ACCOUNT_PER_MINUTE = 10
"""同一個 Google 帳號（驗過憑證之後）每分鐘最多登入幾次。"""
ACCOUNT_PER_MINUTE = 1200
"""登入的人（被分享的人）每個帳號每分鐘最多幾個請求；擁有者不受限。網頁一次刪除、上傳幾百個檔案也用不完，
只擋住拿著憑證一直送請求的程式。"""
PUBLIC_THREADS = 32
"""公開入口有幾條執行緒：一個請求從收到到回應整個送完，占著一條。"""
OTHERS_CONCURRENT = 26
"""公開入口上，擁有者以外的請求同時最多處理幾個；超過的立刻回 503 busy，剩下的執行緒留給擁有者。
次數上限擋的是「一分鐘太多個」，擋不住「十幾個很久的」：那會占滿執行緒，所有人都等不到回應。"""
ANONYMOUS_CONCURRENT = 8
"""其中沒登入的（包括正在登入的）最多幾個。"""
HEAVY_CONCURRENT = 20
"""其中很花時間的（HEAVY_KINDS）最多幾個：剩下的留給清單、登入、換下載票這類很快的。"""
HEAVY_PER_GROUP = 16
"""同一條連結（好幾個人一起開）、同一個帳號、同一把金鑰，很花時間的同時最多幾個。"""
HEAVY_KINDS = {
    "thumbnail": 8, "search": 8, "stats": 4, "archive": 1, "preview": 8, "download": 4, "upload": 4, "hash": 2,
}
"""很花時間的請求，同一個人每一種同時最多幾個。要比網頁與 App 平常同時送的多，而且要算進「前一次的還沒收尾」：
縮圖一次 4 張、最上層搜尋同時 3 個，換資料夾、改了文字重找、快速翻下一張時，前一批在這裡還沒結束。
上傳與下載一次一個檔案。"""
BUSY_RETRY_SECONDS = 5
"""因為同時太多而回 503 busy 時，請用戶端幾秒後再試（Retry-After）。"""
KEY_PER_MINUTE = 1200
"""公開入口上，每一把有效的程式金鑰每分鐘最多幾個請求（跟登入的人一樣）。私人入口不限：那裡只有你自己的裝置。"""
REJECTION_EVENTS_PER_MINUTE = 30
"""公開入口被拒絕的請求，每分鐘最多逐筆寫進活動紀錄幾筆；超過的只計數，併進下一筆。沒通過驗證的全部加起來算，
有身分的（連結、登入的人、程式）每個身分各算。"""
LOGIN_BODY_LIMIT = 16 * 1024

# ---------------------------------------------------------------- 權限

VIEWER, EDITOR, OWNER = "viewer", "editor", "owner"
SHARE_ROLES = (VIEWER, EDITOR)
ROLE_RANK = {VIEWER: 1, EDITOR: 2, OWNER: 3}
ROLE_NAMES = {VIEWER: "檢視", EDITOR: "編輯", OWNER: "擁有者"}

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def higher_role(a: str | None, b: str | None) -> str | None:
    """同一個人有好幾筆分享時取最高的。"""
    if a is None:
        return b
    if b is None:
        return a
    return a if ROLE_RANK[a] >= ROLE_RANK[b] else b


def role_allows(role: str | None, needed: str) -> bool:
    return role is not None and ROLE_RANK[role] >= ROLE_RANK[needed]


def validate_email(value: object) -> str:
    """Google 帳號（Gmail）。一律存小寫：Google 的帳號不分大小寫。"""
    if not isinstance(value, str) or not _EMAIL.match(value.strip()) or len(value.strip()) > 254:
        raise ValueError(f"不像是 Google 帳號的電子郵件：{value!r}")
    return value.strip().lower()


def validate_role(value: object) -> str:
    if value not in SHARE_ROLES:
        raise ValueError(f"權限要是 viewer（檢視）或 editor（編輯）：{value!r}")
    return str(value)


BLOCKED_FOR_OTHERS_EXTENSIONS = frozenset(
    """
    url lnk library-ms searchconnector-ms scf website appref-ms settingcontent-ms theme themepack
    desktopthemepackfile diagcab appinstaller application
    exe com bat cmd scr pif cpl msi msp mst msu msc hta js jse vbs vbe wsf wsh ps1 psm1 ps1xml reg inf jar dll sys
    gadget xll ws wsc sct chm msix msixbundle appx appxbundle cab xbap
    py pyw pyz pyzw pyc
    jnlp rdp
    docm dotm xlsm xltm xlam xla pptm potm ppsm ppam ppa sldm slk iqy ade adp mde accde
    apk apks apkm xapk
    iso img vhd vhdx
    """.split()
)
"""被分享的人與拿連結的人不能上傳的檔案類型：
- 前兩行是 Windows 檔案總管打開資料夾時就會自己去讀的（捷徑、網際網路捷徑、程式庫、搜尋連接器這類可以把圖示指到
  別人的電腦，不用點就會把這台電腦的登入雜湊送出去）。
- 接著兩行是打開就會執行或安裝的；再來是 Python（裝過 Python 的電腦雙擊就執行，也不看「從網路來的」標記）、
  從別的地方下載程式或連到別人電腦的、帶巨集或會去外面讀資料的 Office 檔、Android 的安裝檔（手機上打開就是安裝畫面）。
- 最後一行是磁碟映像：雙擊就掛載成一個磁碟，裡面的檔案不帶「從網路來的」標記，Windows 打開裡面的程式時不會跳警告。
擁有者與程式不受限制。別人放的其他檔案另外有標記擋著（見 Storage.begin_upload 的 from_internet）。
阿舍雲管理不另外寫一份：它按「開啟」時問服務（risky_to_open）。"""
BLOCKED_FOR_OTHERS_NAMES = frozenset({"desktop.ini", "autorun.inf", "folder.htt"})
SCRIPTED_DOCUMENT_EXTENSIONS = frozenset("html htm xhtml mht mhtml svg".split())
"""帶得了腳本的文件：在瀏覽器裡打開，腳本碰不到電腦上的檔案，所以別人可以放；但不從阿舍雲管理直接打開
（網頁可以做得跟登入畫面一模一樣）。"""


def _extension(name: str) -> str:
    """副檔名（小寫、不含點）；沒有就是空的。"""
    _, dot, extension = name.lower().rpartition(".")
    return extension if dot else ""


def blocked_for_others(name: str) -> bool:
    return name.lower() in BLOCKED_FOR_OTHERS_NAMES or _extension(name) in BLOCKED_FOR_OTHERS_EXTENSIONS


def risky_to_open(name: str) -> bool:
    """在放雲端資料夾的電腦上，這種檔案不要一按就打開：可能是別人放的，打開就會執行或看起來像別的東西。"""
    return blocked_for_others(name) or _extension(name) in SCRIPTED_DOCUMENT_EXTENSIONS


def validate_link_quota(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not LINK_QUOTA_MIN_BYTES <= value <= LINK_QUOTA_MAX_BYTES:
        raise ValueError(
            f"資料夾的上限要在 {format_bytes(LINK_QUOTA_MIN_BYTES)} 到 {format_bytes(LINK_QUOTA_MAX_BYTES)} 之間：{value!r}"
        )
    return value


def _web_parts(value: object, label: str):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}不能是空的")
    try:
        parts = urlsplit(value.strip())
        parts.port  # noqa: B018  埠號不是數字時在這裡丟 ValueError
    except ValueError:
        raise ValueError(f"{label}的格式不對：{value!r}") from None
    local = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme not in ("https", "http") or not parts.hostname or (parts.scheme == "http" and not local):
        raise ValueError(f"{label}要是 https://…（本機測試可以用 http://localhost）：{value!r}")
    if parts.username or parts.password:
        raise ValueError(f"{label}裡不能有帳號密碼：{value!r}")
    return parts


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")


def validate_origin(value: object) -> str:
    """網頁的來源（例如 https://name.github.io）。只接受 https；本機測試用的 localhost 例外。"""
    parts = _web_parts(value, "網頁的來源")
    if parts.path.strip("/") or parts.query or parts.fragment:
        raise ValueError(f"網頁的來源只寫到網域（與埠號），後面不要接路徑：{value!r}")
    return origin_of(str(value).strip())


APP_USER_AGENT = re.compile(r"^ArthurDriveApp/[0-9A-Za-z.+-]{1,40} \((Android|Windows|macOS|iOS)[ ;)]")
"""阿舍雲端硬碟 App 送的 User-Agent：ArthurDriveApp/<版本> (<系統> <系統版本>)。"""


def app_platform(user_agent: str | None) -> str | None:
    """從 User-Agent 認出阿舍雲端硬碟 App 與它的系統（Android、Windows、macOS、iOS）；不是 App 回 None。

    User-Agent 是用戶端自己說的，只拿來在活動紀錄分類（網頁或 App），不拿來決定任何權限。
    """
    match = APP_USER_AGENT.match(user_agent or "")
    return match.group(1) if match else None


_APP_VERSION = re.compile(r"^(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$")
_APP_UA_VERSION = re.compile(r"^ArthurDriveApp/([0-9]+)\.([0-9]+)\.([0-9]+)(?=[+\-\s]|$)")


def validate_app_version(value: object) -> str | None:
    """App 的最低可用版本（阿舍雲管理裡設）：空的或 None＝不限，否則一定要是 x.y.z。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"App 的最低版本要是 x.y.z 這樣的字串：{value!r}")
    text = value.strip()
    if not text:
        return None
    if not _APP_VERSION.match(text):
        raise ValueError(f"App 的最低版本要寫成 x.y.z（例如 1.1.0）：{value!r}")
    return text


def app_version(user_agent: str | None) -> tuple[int, int, int] | None:
    """從 App 的 User-Agent（ArthurDriveApp/<版本>[+組建編號] (...)）取出版本；不是 App 或看不懂回 None。"""
    match = _APP_UA_VERSION.match(user_agent or "")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else None


def app_too_old(user_agent: str | None, minimum: str | None) -> bool:
    """App 的版本低於最低可用版本。不是 App（網頁）、沒設最低版本、看不懂版本的都不擋：
    User-Agent 是用戶端自己說的，這只是請舊版 App 更新的提醒，不是安全的關卡。"""
    if not minimum:
        return False
    version = app_version(user_agent)
    if version is None:
        return False
    low = tuple(int(part) for part in minimum.split("."))
    return version < low


GOOGLE_CLIENT_ID_SUFFIX = ".apps.googleusercontent.com"
MAX_APP_CLIENT_IDS = 10


def validate_client_id(value: object) -> str:
    """Google 的 OAuth 用戶端 ID（…apps.googleusercontent.com）。"""
    text = str(value).strip() if isinstance(value, str) else ""
    if not text.endswith(GOOGLE_CLIENT_ID_SUFFIX) or len(text) <= len(GOOGLE_CLIENT_ID_SUFFIX) or len(text) > 200:
        raise ValueError(f"Google 用戶端 ID 的結尾應該是 {GOOGLE_CLIENT_ID_SUFFIX}：{value!r}")
    return text


def validate_client_ids(values: object) -> list[str]:
    """App 用的 Google 用戶端 ID 清單：去掉重複，最多 MAX_APP_CLIENT_IDS 個。"""
    if not isinstance(values, (list, tuple)):
        raise ValueError("App 用的 Google 用戶端 ID 要是清單")
    result: list[str] = []
    for value in values:
        text = validate_client_id(value)
        if text not in result:
            result.append(text)
    if len(result) > MAX_APP_CLIENT_IDS:
        raise ValueError(f"App 用的 Google 用戶端 ID 最多 {MAX_APP_CLIENT_IDS} 個")
    return result


def validate_web_url(value: object) -> str:
    """網頁的網址（例如 https://name.github.io/ 或 https://name.github.io/arthur-drive-web/）。

    連結與分享的網址都從這裡組出來；它的來源也自動算進允許的網頁來源。
    """
    parts = _web_parts(value, "網頁的網址")
    if parts.query or parts.fragment:
        raise ValueError(f"網頁的網址後面不要接 ? 或 #：{value!r}")
    path = parts.path or "/"
    if not path.endswith("/") and not path.endswith(".html"):
        path += "/"
    return origin_of(str(value).strip()) + path


def validate_setting_int(name: str, value: object) -> int:
    """SETTING_LIMITS 裡的數字設定：整數、在範圍內。"""
    low, high, _default = SETTING_LIMITS[name]
    label = SETTING_NAMES[name]
    if isinstance(value, bool):
        raise ValueError(f"{label}要是整數：{value!r}")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{label}要是整數：{value!r}")
        value = int(value)
    try:
        number = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{label}要是整數：{value!r}") from None
    if not low <= number <= high:
        raise ValueError(f"{label}要在 {low} 到 {high} 之間：{number}")
    return number


# ---------------------------------------------------------------- 預覽

# 只有這幾種類型可以在網頁上預覽，類型由這張表決定，不採用上傳者說的類型。
# 不含 SVG 與 HTML：它們可以帶腳本。上限是網頁一次載入記憶體的大小。
PREVIEW_TYPES: dict[str, tuple[str, str]] = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
    ".bmp": ("image", "image/bmp"),
    ".avif": ("image", "image/avif"),
    ".txt": ("text", "text/plain; charset=utf-8"),
    ".md": ("text", "text/plain; charset=utf-8"),
    ".csv": ("text", "text/plain; charset=utf-8"),
    ".log": ("text", "text/plain; charset=utf-8"),
    ".json": ("text", "text/plain; charset=utf-8"),
    ".pdf": ("pdf", "application/pdf"),
    ".mp3": ("audio", "audio/mpeg"),
    ".m4a": ("audio", "audio/mp4"),
    ".wav": ("audio", "audio/wav"),
    ".ogg": ("audio", "audio/ogg"),
    ".flac": ("audio", "audio/flac"),
    ".mp4": ("video", "video/mp4"),
    ".webm": ("video", "video/webm"),
}
IMAGE_DECODERS = ("PNG", "JPEG", "GIF", "WEBP", "BMP", "AVIF")
"""做縮圖時准許用的解碼器：就是上面那幾種圖片。沒有限制的話，Pillow 會照檔案的內容（不看副檔名）去試它支援的
每一種格式，其中有交給外部程式處理的（EPS 會執行 Ghostscript）。"""
PREVIEW_LIMITS = {"image": 50 * MB, "text": 2 * MB, "pdf": 100 * MB, "audio": 100 * MB, "video": 200 * MB}


def preview_type(name: str) -> tuple[str, str] | None:
    """檔名 → (預覽的種類, Content-Type)；不能預覽的回 None。"""
    return PREVIEW_TYPES.get(os.path.splitext(name)[1].lower())


MINUTES_PER_DAY = 24 * 60

_HHMM = re.compile(r"^(\d{1,2}):(\d{2})$")


# ---------------------------------------------------------------- 清醒時段


@dataclasses.dataclass(frozen=True)
class Window:
    """每天重複的一段清醒時段，以本地時間的「從午夜起算的分鐘數」表示。

    end 可以是 1440（24:00）；end 小於或等於 start 代表跨過午夜，
    例如 22:00–02:00。
    """

    start: int
    end: int

    def to_dict(self) -> dict[str, str]:
        return {"start": format_minutes(self.start), "end": format_minutes(self.end)}

    def __str__(self) -> str:
        return f"{format_minutes(self.start)}–{format_minutes(self.end)}"


def format_minutes(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_hhmm(text: str, *, allow_24: bool = False) -> int:
    match = _HHMM.match(text.strip())
    if not match:
        raise ValueError(f"時間要寫成像 09:00 這樣：{text!r}")
    hours, minutes = int(match.group(1)), int(match.group(2))
    if minutes >= 60:
        raise ValueError(f"分鐘要在 00 到 59 之間：{text!r}")
    if allow_24 and hours == 24 and minutes == 0:
        return MINUTES_PER_DAY
    if hours >= 24:
        raise ValueError(f"小時要在 00 到 23 之間（結束時間可以寫 24:00）：{text!r}")
    return hours * 60 + minutes


def parse_window(raw: dict[str, str] | str) -> Window:
    """接受 {"start": "09:00", "end": "24:00"} 或 "09:00-24:00"。"""
    if isinstance(raw, str):
        parts = raw.replace("–", "-").split("-")
        if len(parts) != 2:
            raise ValueError(f"時段要寫成像 09:00-24:00 這樣：{raw!r}")
        start_text, end_text = parts
    else:
        try:
            start_text, end_text = raw["start"], raw["end"]
        except (KeyError, TypeError):
            raise ValueError(f"時段要有 start 與 end：{raw!r}") from None
    if not isinstance(start_text, str) or not isinstance(end_text, str):
        raise ValueError(f"時段要寫成像 09:00-24:00 這樣：{raw!r}")
    start = parse_hhmm(start_text)
    end = parse_hhmm(end_text, allow_24=True)
    if start == end:
        raise ValueError(f"時段的開始與結束不能相同：{raw!r}")
    return Window(start, end)


def parse_schedule(raw: Iterable[dict[str, str] | str]) -> tuple[Window, ...]:
    return tuple(parse_window(item) for item in raw)


def occurrences(
    windows: Sequence[Window], since: dt.datetime, until: dt.datetime
) -> list[tuple[dt.datetime, dt.datetime]]:
    """跟 [since, until) 有交集的每一段實際時段（本地時間、naive）。

    回傳的段落已排序，重疊或相接的段落會合併成一段；第一段可能從 since
    之前就開始，最後一段可能延伸到 until 之後。
    """
    if since >= until or not windows:
        return []
    spans: list[tuple[dt.datetime, dt.datetime]] = []
    # 從前一天開始算：前一天開始、跨過午夜的時段可能還沒結束。
    day = since.date() - dt.timedelta(days=1)
    while day <= until.date():
        midnight = dt.datetime.combine(day, dt.time())
        for window in windows:
            start = midnight + dt.timedelta(minutes=window.start)
            end_minutes = window.end if window.end > window.start else window.end + MINUTES_PER_DAY
            end = midnight + dt.timedelta(minutes=end_minutes)
            if end > since and start < until:
                spans.append((start, end))
        day += dt.timedelta(days=1)
    return _merge(spans)


def _merge(spans: Iterable[tuple[dt.datetime, dt.datetime]]) -> list[tuple[dt.datetime, dt.datetime]]:
    merged: list[tuple[dt.datetime, dt.datetime]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def online_spans(
    *,
    now: dt.datetime,
    windows: Sequence[Window],
    days: int = HELLO_SCHEDULE_DAYS,
    keep_awake_until: dt.datetime | None = None,
    skip_until: dt.datetime | None = None,
) -> list[tuple[dt.datetime, dt.datetime]]:
    """接下來 days 天，host 預計醒著的時段（本地時間、naive），讓用戶端知道什麼時候來試。

    跟 decide_awake 同一套規則：按了「現在可以睡了」，skip_until 以前開始的時段不算
    （那些時段不會被叫醒）；「保持清醒到幾點」算成從現在到那個時間的一段。
    有傳輸撐住的時間不算，那不是事先能承諾的。
    """
    spans = occurrences(windows, now, now + dt.timedelta(days=days))
    if skip_until is not None and now < skip_until:
        spans = [(start, end) for start, end in spans if start >= skip_until]
    if keep_awake_until is not None and now < keep_awake_until:
        spans = _merge([*spans, (now, keep_awake_until)])
    return spans


@dataclasses.dataclass(frozen=True)
class AwakeDecision:
    hold: bool
    """要不要請 Windows 不要自動睡眠。"""
    reasons: tuple[str, ...]
    """撐住的原因："window"（在時段內）、"manual"（保持清醒到幾點）、"transfer"（有傳輸在進行或剛傳完）。"""
    current_window: tuple[dt.datetime, dt.datetime] | None
    """現在所在的時段；按了「現在可以睡了」也還是會列出。"""
    next_wake: dt.datetime | None
    """下一次要把電腦叫醒的時間，也就是下一個時段的開始。"""
    reevaluate_at: dt.datetime | None
    """下一次情況會改變的時間，到時要重新判斷。"""


def decide_awake(
    *,
    now: dt.datetime,
    windows: Sequence[Window],
    keep_awake_until: dt.datetime | None = None,
    skip_until: dt.datetime | None = None,
    transfer_hold_until: dt.datetime | None = None,
) -> AwakeDecision:
    """依時段、手動設定與傳輸狀態，決定現在要不要撐住不睡。所有時間都是本地時間（naive）。

    - skip_until：按了「現在可以睡了」，在這個時間以前不因為時段撐住。
    - keep_awake_until：按了「保持清醒到幾點」。
    - transfer_hold_until：因為傳輸最多撐到這個時間（見 awake.Activity）；不必因為傳輸撐住是 None。
    """
    spans = occurrences(windows, now - dt.timedelta(days=1), now + dt.timedelta(days=8))
    current = next(((start, end) for start, end in spans if start <= now < end), None)
    skipping = skip_until is not None and now < skip_until
    manual = keep_awake_until is not None and now < keep_awake_until
    transferring = transfer_hold_until is not None and now < transfer_hold_until

    reasons: list[str] = []
    if current is not None and not skipping:
        reasons.append("window")
    if manual:
        reasons.append("manual")
    if transferring:
        reasons.append("transfer")

    floor = skip_until if skipping else now
    next_wake = next((start for start, _ in spans if start > now and start >= floor), None)

    candidates = [
        current[1] if current is not None else None,
        next_wake,
        keep_awake_until if manual else None,
        skip_until if skipping else None,
        transfer_hold_until if transferring else None,
    ]
    future = [moment for moment in candidates if moment is not None and moment > now]
    return AwakeDecision(
        hold=bool(reasons),
        reasons=tuple(reasons),
        current_window=current,
        next_wake=next_wake,
        reevaluate_at=min(future) if future else None,
    )


# ---------------------------------------------------------------- 空間上限

ITEM_MIN_BYTES = 4096
"""用量裡每個項目（檔案或資料夾）至少算這麼多，也就是 NTFS 一個叢集。空的資料夾與很小的檔案在硬碟上一樣要占位置，
掃描、搜尋、備份也都要走過；只算內容的話它們都是 0，個數就沒有任何上限。"""


def item_cost(size: int = 0) -> int:
    """一個項目在用量裡算多少：內容的大小，至少 ITEM_MIN_BYTES（資料夾沒有內容，就是這個數）。"""
    return max(size, ITEM_MIN_BYTES)


@dataclasses.dataclass(frozen=True)
class SpaceVerdict:
    ok: bool
    code: str | None = None
    message: str | None = None


def check_space(
    *,
    used: int,
    reserved: int,
    incoming: int,
    quota: int,
    disk_free: int,
    min_free: int = MIN_FREE_DISK_BYTES,
) -> SpaceVerdict:
    """新寫入 incoming 位元組之前的檢查。

    used 是雲端資料夾目前的用量（含垃圾桶），reserved 是其他正在上傳、
    已經預留的量。用量本來就超過上限時（例如你直接用檔案總管放進大量
    檔案），所有經過阿舍雲的上傳都會被拒絕，直到清出空間或調高上限。
    """
    if used + reserved + incoming > quota:
        return SpaceVerdict(
            False,
            "quota_exceeded",
            f"阿舍雲的空間已滿：已用 {format_bytes(used)}，上限 {format_bytes(quota)}，"
            f"這次要用 {format_bytes(incoming)}",
        )
    if disk_free - reserved - incoming < min_free:
        return SpaceVerdict(
            False,
            "disk_full",
            f"這台電腦的硬碟快滿了：剩 {format_bytes(disk_free)}，至少要留 {format_bytes(min_free)}",
        )
    return SpaceVerdict(True)


def format_bytes(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    value = float(count)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if value < 100 else f"{value:.0f} {unit}"
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- 雲端資料夾的備份

BACKUP_INTERVAL_HOURS: tuple[int, int, int] = (1, 168, 1)
"""多久檢查一次有沒有改過的檔案要備份：(最小, 最大, 預設) 小時。沒有改動的那一輪什麼都不做。"""
BACKUP_FILES_DIR = "雲端資料夾"
"""備份位置裡放雲端資料夾內容的子資料夾。"""
BACKUP_DATABASE_DIR = "資料庫備份"
"""備份位置裡放資料庫備份（設定、分享、連結）的子資料夾。"""
BACKUP_MTIME_TOLERANCE_NS = 2_000_000_000
"""比對修改時間的容許誤差：FAT／exFAT 的外接硬碟只記到 2 秒。備份位置記得住精確的修改時間（NTFS）時
改用 BACKUP_MTIME_PRECISE_TOLERANCE_NS，2 秒內同樣大小再存一次的也看得出來。"""
BACKUP_MTIME_PRECISE_TOLERANCE_NS = 1_000
"""備份位置記得住精確的修改時間時的容許誤差（NTFS 記到 100 奈秒，比這個細的部分會被捨去）。"""
BACKUP_RECOPY_SHIFT_NS = 3600 * 1_000_000_000
"""複製時來源又被改了：備份那一份的修改時間往前調這麼多，不管容許誤差多少，下一輪一定看得出不同而再複製。"""
BACKUP_FAILED_KEEP = 50
"""一輪備份最多記幾個複製失敗的檔案（總數另外記）。"""


def validate_backup_interval(value: object) -> int:
    low, high, _ = BACKUP_INTERVAL_HOURS
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"備份週期要是整數（小時）：{value!r}")
    if not low <= value <= high:
        raise ValueError(f"備份週期要在 {low} 到 {high} 小時之間：{value}")
    return value


def _inside(child: str, parent: str) -> bool:
    child, parent = os.path.normcase(child.rstrip("\\/")), os.path.normcase(parent.rstrip("\\/"))
    return child == parent or child.startswith(parent + os.sep)


def check_backup_folder(value: object, *, data_root: str | None, home: str) -> str:
    """備份位置：完整路徑，不能跟雲端資料夾或服務的設定資料夾重疊。回傳整理過的完整路徑。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("要設定備份位置")
    folder = value.strip()
    if not os.path.isabs(folder) or (os.name == "nt" and not (folder[1:3] == ":\\" or folder.startswith("\\\\"))):
        raise ValueError(f"備份位置要寫完整的路徑，例如 F:\\ArthurDrive 備份：{folder}")
    folder = os.path.normpath(folder)
    if data_root and (_inside(folder, data_root) or _inside(data_root, folder)):
        raise ValueError(f"備份位置不能在雲端資料夾裡面，也不能包含雲端資料夾：{folder}")
    if _inside(folder, home) or _inside(home, folder):
        raise ValueError(f"備份位置不能跟服務的設定資料夾重疊：{folder}")
    return folder


def same_drive(first: str, second: str) -> bool:
    """兩個路徑在不在同一個磁碟代號（或同一個網路分享）上。"""
    return os.path.normcase(os.path.splitdrive(first)[0]) == os.path.normcase(os.path.splitdrive(second)[0])


def backup_unchanged(
    source_size: int,
    source_mtime_ns: int,
    target_size: int,
    target_mtime_ns: int,
    tolerance_ns: int = BACKUP_MTIME_TOLERANCE_NS,
) -> bool:
    """備份裡的檔案跟雲端資料夾的一樣（大小相同、修改時間在容許誤差內）就不用再複製。"""
    return source_size == target_size and abs(source_mtime_ns - target_mtime_ns) <= tolerance_ns
