# 中文

## arthur-drive-host — 阿舍雲服務

阿舍雲在 host（放雲端資料夾的那台 Windows 電腦）上執行的服務：管雲端資料夾裡的檔案、程式的金鑰、垃圾桶、空間上限、清醒時段與喚醒，以及網頁的 Google 登入、分享與連結。它有三個入口：阿舍雲管理用的管理入口、你的程式經由 `tailscale serve` 連進來的私人入口、網頁經由 Tailscale Funnel 連進來的公開入口。這份文件分成兩個獨立的部分，請依需求閱讀:

- **[專案報告](#專案報告)**：為什麼這樣設計、遇到什麼問題、怎麼解的
- **[架設 SOP](#架設-sop)**：平常怎麼執行、怎麼從原始碼安裝與啟動、有哪些管理指令、怎麼跑測試與打包

這兩部分刻意分開，不要交叉閱讀；報告是背景知識，SOP 是操作手冊。

---

## 專案報告

### 這是什麼

Python 3.12 + Flask + cheroot + SQLite 的服務，只聽 127.0.0.1。平常打包成執行檔、跟 Windows App「阿舍雲管理」裝在一起，由阿舍雲管理在你登入 Windows 後啟動並看顧；設定都在阿舍雲管理裡改。也可以不經過阿舍雲管理，直接在命令列執行與管理（`arthur-drive-host …`）。

「資料夾就是雲端」：服務每次都直接讀磁碟，沒有另外的索引，也沒有匯入或同步的步驟。你用檔案總管放進去、改名、搬動、刪除，阿舍雲上立刻就是那個樣子。

### 系統架構

這個資料夾在專案裡的位置：

```
arthur-drive/                      （專案外層，本身不部署）
├── arthur-drive-host/             （這個資料夾）
│   ├── src/arthur_drive_host/
│   ├── packaging/                 （打包成執行檔）
│   └── tests/
├── arthur-drive-manager/          （阿舍雲管理：啟動並看顧這個服務，經由管理入口管理）
├── arthur-drive-web/              （網頁：經由公開入口讀寫）
├── arthur-drive-client/           （給程式用的模組：經由私人入口讀寫；這裡的端對端測試會用到）
└── data/                          （雲端資料夾的一個例子，不進版控；位置自選）
```

三個入口：

```
阿舍雲管理、管理指令 ─▶ 127.0.0.1:<系統挑的埠>        管理入口 /admin/v1：每次啟動才產生的權杖
另一台裝置上的程式
  ─ https://<host 的名稱>.<tailnet>.ts.net:8443（tailscale serve；只有同一個 tailnet 的裝置連得到）
  ─▶ 127.0.0.1:47421                                私人入口 /api/v1：程式的金鑰
瀏覽器裡的網頁
  ─ https://<host 的名稱>.<tailnet>.ts.net（Tailscale Funnel，443；網際網路上誰都連得到）
  ─▶ 127.0.0.1:47422                                公開入口 /web/v1：Google 登入，或連結
                         │
                         ▼
          權限 → 路徑安全層 → 存放 → 雲端資料夾
```

服務裡另外有三件常駐的事：清醒管理（時段內撐住不睡、時段開始時叫醒電腦）、監看雲端資料夾（檔案總管做的改動寫進活動紀錄），以及維護工作（服務啟動與每個時段開始時：清暫存、清過期的垃圾桶（有設保留天數時）、紀錄與登入憑證、重新計算用量）。

資料放在兩個地方：

```
%LocalAppData%\ArthurDrive\         （服務自己的資料，不在雲端資料夾裡）
├── arthur-drive.db                （SQLite：設定、程式金鑰的雜湊、分享、連結、人員、登入憑證的雜湊、
│                                    垃圾桶、檢查碼快取、活動紀錄）
├── runtime.json                   （執行中才有：管理入口的埠號與權杖、各入口的埠號、狀態）
└── logs\host.log                  （滿 20 MB 時舊的改名成 host.log.old）

<雲端資料夾>\
├── apps\<程式名稱>\                （每個程式預設能讀寫的範圍）
├── …你自己放的任何檔案…
└── .arthur-drive\                 （隱藏；服務自己用，三個入口都碰不到）
    ├── tmp\                       （上傳中的暫存檔）
    └── trash\<編號>\<原本的名稱>    （垃圾桶，預設不自動清）
```

`host.log` 記服務的啟動與停止、常駐工作的狀態和錯誤，不記一般的請求。只有處理超過 3 秒才回應的請求會記一行「慢請求」，寫下方法、路由的樣式（不含實際的路徑與下載票）、花了幾秒和狀態碼，上傳不記。用戶端說等不到回應、這裡卻沒有慢請求的紀錄，就表示慢在服務之外（頻寬、Funnel、Tailscale）。

### 為什麼自己寫服務，不用現成的檔案伺服器

最早打算直接用現成的 copyparty。放棄的原因有兩個：它的帳號是密碼制，做不到「照 Google 帳號對個別檔案或資料夾授權」；公開入口又要求「沒通過授權的請求，在讀任何上傳內容之前就拒絕」，而且每條路由都經過同一個授權函式。這兩件事都要自己掌握請求的處理順序，所以改成自己寫。

### 三個入口，各自是獨立的程式

- 三個入口各有一個 cheroot 伺服器、各聽各的埠，全部只聽 127.0.0.1。公開入口裡根本沒有管理的路由，不是「有但擋掉」：路由寫錯一條，也不會在網際網路上多出一個管理功能。公開入口上有兩個各自驗身分的 Flask 程式：`/api/` 開頭的交給程式的 API（只認金鑰，見「程式也能走公開入口」），其他的交給網頁的 API（認 Google 登入憑證與連結）。
- 管理入口的埠號每次由系統挑。私人入口預設 47421、公開入口預設 47422，可以在設定裡改。預設值刻意放在 Windows 隨機分配的範圍（49152–65535）之外：那個範圍裡的埠，系統隨時會分給別的連線（包括服務自己的管理入口），Hyper-V／WSL 也會整段保留，開機後偶爾就綁不上。
- 啟動順序與交接：管理入口最先開，接著依序印出這幾行（每行都立刻送出），阿舍雲管理照它們判斷狀態，格式要兩邊一起改：

  ```
  ARTHUR_DRIVE_ADMIN_PORT=<埠號>
  ARTHUR_DRIVE_STATE=running | setup_required | problem
  ARTHUR_DRIVE_PRIVATE_PORT=<埠號>     （兩個入口開了才印）
  ARTHUR_DRIVE_PUBLIC_PORT=<埠號>
  ```

  還沒設定雲端資料夾（或設定的資料夾不見了）時只開管理入口，狀態是 `setup_required`；阿舍雲管理（或 `setup` 指令）選好資料夾後，服務開另外兩個入口，再印一次狀態行。
- 先接好停止的訊號，才印出埠號：看到埠號的一方可能馬上就要它停，這時還用預設的處理方式，行程會被直接結束，來不及收尾。
- 同一個設定資料夾同時只能有一個服務（具名的 mutex）。第二個會以結束代碼 3 結束，阿舍雲管理靠這個代碼分辨「已經有一個在執行」，不當成啟動失敗一直重試。

### 管理入口：照 Syncthing 的做法擋掉瀏覽器

管理入口只聽 127.0.0.1，但這台電腦上的瀏覽器也打得到 127.0.0.1：惡意網頁可以借你的瀏覽器打本機的服務。Syncthing 的本機管理介面用金鑰與 Host 標頭檢查擋這件事（[REST 文件](https://docs.syncthing.net/dev/rest.html)、[FAQ](https://docs.syncthing.net/users/faq.html)），這裡照做：

- 每個請求都要帶權杖。權杖每次啟動才產生：阿舍雲管理用環境變數 `ARTHUR_DRIVE_ADMIN_TOKEN` 交給服務（服務讀了就從自己的環境變數裡拿掉，不傳給子行程），沒給的話服務自己產生。權杖連同埠號寫在 `runtime.json`，那個資料夾只有這台電腦上的你讀得到。比對用固定時間的比較（`hmac.compare_digest`）。
- Host 標頭只接受 `127.0.0.1` 或 `localhost` 加上這個埠號，擋 DNS rebinding。
- 帶 `Origin` 或 `Sec-Fetch-Site` 標頭的請求一律拒絕：阿舍雲管理與管理指令發的請求沒有這兩個標頭，有的就是瀏覽器裡的網頁在打。
- 被拒絕的請求寫進活動紀錄，每分鐘最多 10 筆，超過的只計數。

管理指令也走這個入口，跟阿舍雲管理用同一組 API：指令從 `runtime.json` 找到埠號與權杖，再問一次確認服務還在。服務沒在執行時只有三個例外：`setup` 直接記下雲端資料夾（第一次設定）、`status` 直接讀資料庫（唯讀）、`doctor` 只檢查 Tailscale。第一階段的做法是指令直接寫資料庫、改了設定再用具名事件通知服務；加了阿舍雲管理之後，同一份設定會有兩條寫入的路、兩套檢查，遲早不一致，所以改成只有服務寫。

改設定時先全部檢查過才寫入，有一項不對就一項都不改。雲端資料夾與兩個入口的埠號要重新啟動服務才生效，回應裡會標出來。

踩到的坑：改了清醒時段或「保持清醒到幾點」之後，原本只叫醒清醒管理的執行緒就回應，回應裡「現在撐不撐住」是它還沒看到新設定時的判斷。改成每次要求都編號，等「開始判斷時已經看到這次要求」的那一次判斷完才回應（最多等 2 秒）。`test_refresh_waits_for_a_judgement_that_saw_the_new_settings` 記錄這件事。

### 私人入口：只聽 127.0.0.1，交給 tailscale serve

- `tailscale serve` 在 8443 埠處理 HTTPS（憑證是 Tailscale 替 `<名稱>.<tailnet>.ts.net` 申請的），再轉到 127.0.0.1:47421；只有登入同一個 Tailscale 帳號（tailnet）的裝置連得到，不必在 Windows 防火牆開任何埠。[shettyhari/Personal-cloud-storage](https://github.com/shettyhari/Personal-cloud-storage) 用的是一樣的拓撲：Windows 電腦、Python 服務、`tailscale serve`。
- 用 8443 而不是 443：公開到網際網路的 Funnel 只能用 443、8443、10000 這三個埠（[Tailscale Funnel 文件](https://tailscale.com/kb/1223/funnel)），443 留給公開入口。`doctor` 會檢查 8443 有沒有被誤開成 Funnel。
- 啟用 HTTPS 之後，機器名稱會出現在公開的憑證透明度紀錄裡；研究者就是這樣列出數千個活著的 Funnel 節點（[tprynn](https://tprynn.github.io/2023/07/10/tailscale-funnel-scanning.html)、[Attack Research](https://www.attackresearch.com/post/private-until-it-isn-t-frictionless-exposure-via-tailscale-funnels)）。所以機器要先改成不含個人資訊的名稱。
- 每個請求都要帶 `Authorization: Bearer <金鑰>`。每個程式一把金鑰、一個能讀寫的根資料夾（預設 `apps/<名稱>`）。金鑰只在建立時出現一次，資料庫只存 SHA-256 與開頭 7 個字（讓你認得是哪一把）。停用或換掉金鑰後，下一個請求就被拒絕：每個請求都現查資料庫，不靠快取。
- 不信任轉送來的身分標頭：這台電腦上的任何程式都連得到 127.0.0.1，`Tailscale-User-Login` 這類標頭可以自己填，只在被拒絕的紀錄裡留作參考（長度有上限）。

程式的 API（私人入口與公開入口都有，路徑相同）：

| 方法與路徑 | 做什麼 |
|---|---|
| `GET /api/v1/hello` | 程式名稱、根資料夾、host 的時間、接下來 14 天的清醒時段、空間用量、協定版本 |
| `GET /api/v1/entries/<路徑>` | 列出資料夾，或一個檔案的資訊（加 `?sha256=1` 另外算檢查碼） |
| `DELETE /api/v1/entries/<路徑>` | 刪除檔案或資料夾（進垃圾桶） |
| `POST /api/v1/uploads` | 上傳前的檢查（`path`、`size`、`sha256`） |
| `PUT /api/v1/content/<路徑>` | 上傳（要帶 `Content-Length` 與 `X-Arthur-Sha256`） |
| `GET /api/v1/content/<路徑>` | 下載（支援 Range 與條件式請求） |

路徑都是相對於程式的根資料夾。錯誤一律回 JSON `{"error": 代碼, "message": 說明}`，例如 `unauthorized`（401）、`bad_path`（400）、`forbidden`（403）、`not_found`（404）、`conflict`（409）、`checksum_mismatch`（422）、`busy`（503，帶 `Retry-After`）、`quota_exceeded` 與 `disk_full`（507）；從公開入口來的另外有 `public_disabled`（503）與 `public_not_allowed`（403）。

### 程式也能走公開入口：裝置不必裝 Tailscale

- 為什麼：只開私人入口的話，每台要跑程式的裝置都得裝 Tailscale、登入你的帳號，手機 App、別人的電腦、雲端平台上的程式都很難做到。公開入口本來就經過 Funnel 開到網際網路上，程式走同一個網址、帶金鑰，任何能發 HTTPS 請求的裝置與語言都能用。
- 這是刻意放寬的：最早的設計是公開入口上完全沒有金鑰的路由。改成每個程式各自決定：阿舍雲管理的「程式」頁（或 `app public-on <名稱>`）打開「允許從網際網路連」才行，預設不允許；公開入口的總開關關著時也不行。私人入口不受這兩個開關影響。
- 防護：
  - 金鑰是 256 位元的隨機碼、只存雜湊，猜不到；跟私人入口一樣，程式只碰得到自己的根資料夾，停用或換金鑰後下一個請求就被拒絕。
  - 沒帶有效金鑰的請求，跟網頁那邊一樣全部加起來每分鐘最多 120 個（超過回 429），寫進活動紀錄的每分鐘最多 30 筆；都在讀上傳內容之前就拒絕。
  - 帶 `Origin` 標頭的請求一律拒絕：程式不會帶，帶的是瀏覽器裡的網頁。這樣外流的金鑰也不能被別人的網頁拿去用。
  - 不採用任何轉送來的身分標頭，被拒絕的紀錄也不記它們。
  - 金鑰外流時（例如放進發布出去的 App 被拆出來），能碰到的只有那個程式的資料夾；換一把金鑰，舊的立刻失效。
- 代價：電腦睡著時經過 Funnel 會收到什麼（逾時、拒絕連線，或 Tailscale 回的錯誤頁）還沒實測；不是阿舍雲回的回應，client 一律當成「連不上」、留在佇列。直接打 HTTP 的程式要自己處理重試。速度看 Funnel，100 MB 左右的檔案多快也還沒量過。
- `hello` 的回應多了 `entrance`（`public` 或 `private`），看得出這次走的是哪個入口。

不用 Python 的程式直接打 HTTP 就好（下面用 curl；`<網址>` 是 `https://<這台的名稱>.<tailnet>.ts.net`，私人入口再加 `:8443`）：

```powershell
# 確認連得上、金鑰對
curl.exe -H "Authorization: Bearer <金鑰>" <網址>/api/v1/hello
# 上傳：先算 SHA-256（PowerShell：(Get-FileHash report.pdf).Hash.ToLower()）
curl.exe -X PUT -H "Authorization: Bearer <金鑰>" -H "X-Arthur-Sha256: <檢查碼>" --data-binary "@report.pdf" <網址>/api/v1/content/2026/report.pdf
# 下載、列出、刪除
curl.exe -H "Authorization: Bearer <金鑰>" -o report.pdf <網址>/api/v1/content/2026/report.pdf
curl.exe -H "Authorization: Bearer <金鑰>" <網址>/api/v1/entries/2026
curl.exe -X DELETE -H "Authorization: Bearer <金鑰>" <網址>/api/v1/entries/2026/report.pdf
```

- 上傳要帶 `Content-Length`（curl 會自己帶）與內容的 SHA-256；檢查碼對不上回 422，正式位置不會出現半個檔案。大檔可以先 `POST /api/v1/uploads` 問一次，被拒絕就不必送內容。
- 同一個位置再上傳一次就是覆蓋，舊的進垃圾桶；不必先刪。

### 公開入口：假設網址人人知道

Funnel 的主機名稱會進憑證透明度紀錄，所以假設公開入口的網址人人知道：

- 不用登入就碰得到的只有 ping、登入、登入狀態，以及拿著連結（不公開的還要登入）或一次性下載票的請求。其他請求沒帶有效的登入憑證就是 401，什麼都列不出來。
- 公開入口有總開關，預設關著：關著時每個請求（包括程式的請求）都回 503 `public_disabled`。在阿舍雲管理的設定裡打開。
- 沒帶有效登入憑證或連結的請求，全部加起來每分鐘最多 120 個（權杖桶，可以一次用完，應付網頁剛打開時的一小波請求），超過回 429；登入（每次都要向 Google 驗證）全部加起來每分鐘最多 20 次；登入請求的內容最多 16 KB。拿著有效連結的請求，每一條連結各自每分鐘最多 600 個：連結會被轉貼，不能讓拿到的人一直送請求、讓服務一直讀磁碟、寫資料庫（網頁一次上傳一百個檔案大約兩三百個請求，一次用得完）。
- 只有全域的上限，沒有「每個位址」的上限：Funnel 轉進來的請求帶不帶訪客的位址還沒確認，`X-Forwarded-For` 不信任。
- 被拒絕的請求寫進活動紀錄，每分鐘最多 30 筆，超過的只計數、併進下一筆。私人入口每次拒絕都記一筆是因為前面有 Tailscale 擋著；這裡不設上限的話，任何人都能靠一直送請求讓這台電腦一直寫磁碟。
- 踩到的坑：一開始 CORS 的預檢請求（OPTIONS）也算進沒登入的上限。網頁一次上傳幾百個檔案，每個網址各一次預檢，就把額度用光，已經登入的人每個動作都卡住；有人一直亂送請求也一樣。預檢與拿著有效下載票的請求都不碰資料庫，改成不算在內。
- 只接受設定好的網頁來源（CORS）：網頁網址的來源，加上另外允許的來源（例如本機測試用的 `http://localhost:8000`）。不用 cookie，別的網站沒辦法借瀏覽器替你發請求；不信任任何轉送來的身分標頭。
- 上傳跟私人入口一樣分兩步：`POST …/uploads` 先在送出任何內容之前回答權限、大小、空間、位置，同名的檔案回 `exists`，讓網頁先問要不要覆蓋；`PUT …/content/<路徑>` 再送內容，覆蓋要帶 `X-Arthur-Overwrite: 1`。瀏覽器的上傳送到一半被拒絕時常常只看得到「連線中斷」，先問過就不會開始送。被分享的人單檔上限 1 GB（你自己不受限），也不能順便建出上層資料夾。
- 被分享的人與拿連結的人不能上傳捷徑與程式這類檔案（415 `blocked_type`）：`.url`、`.lnk`、`.library-ms`、`.searchConnector-ms` 這類檔案總管打開資料夾就會自己去讀，圖示可以指到別人的電腦，不用點就會把這台電腦的登入雜湊送出去；`.exe`、`.bat`、`.ps1`、`.hta` 這類打開就會執行，雲端資料夾裡的檔案又沒有「從網路下載」的標記擋著。清單在 `rules.BLOCKED_FOR_OTHERS_EXTENSIONS`，只看最後一個副檔名；你自己與程式不受限制。
- 檔案回應一律 `nosniff` 與 `Content-Security-Policy: sandbox`。下載強制存檔；只有圖片、純文字、影音、PDF 允許在網頁裡預覽，類型照服務自己依副檔名的對照表，不採用上傳者說的類型，大小也有上限（圖片 50 MB、文字 2 MB、PDF 與音訊 100 MB、影片 200 MB）。
- 下載用一次性的票：網頁先用登入憑證換一張 60 秒內有效、只能用一次、綁定單一檔案的票，再用票下載，登入憑證不會出現在網址裡。用票的時候再走一次權限檢查（發票之後權限可能剛被收回），登入的人的票也綁著發票時的那一個登入憑證：發票之後登出、被「登出所有裝置」或過期，票跟著失效。票只放在記憶體裡。

### 網頁登入：Google 的憑證只驗一次

- Google 的 ID token 大約一小時就過期，拿它當每個請求的通行證，使用者會在工作中途被登出。所以它只在 `POST /web/v1/auth/login` 驗一次（google-auth 驗簽章、發行者、對象是你的 Google 用戶端 ID、到期時間，而且電子郵件要是驗證過的），之後改用服務發的登入憑證（[Google：驗證 ID token](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token)）。
- 登入憑證是不透明的隨機字串，資料庫只存 SHA-256；閒置 90 天才過期，每用一次重新起算；不論用得多勤，發出 180 天一定過期（被偷走的憑證不能靠偶爾用一次永遠有效；網頁遇到 401 會請人重新登入並重送原本的請求）。「最後使用時間」最多每小時寫一次資料庫；過期的在維護工作裡清掉。登出時刪掉；阿舍雲管理可以撤銷某個人的全部登入、或單一裝置。
- 阿舍雲端硬碟 App 也走同一個登入。Android 版用網頁的用戶端 ID 當伺服器用戶端，拿到的憑證對象就是網頁的 ID；Windows／Mac 版用另一個「桌面應用程式」類型的用戶端，對象是它的 ID。所以服務接受「網頁的用戶端 ID」加上設定 `app_client_ids`（阿舍雲管理設定頁的「App 用的 Google 用戶端 ID」，最多 10 個）裡的任何一個；`ping` 照舊只回網頁的 ID。
- 不是擁有者、也沒有任何分享的帳號登入，回 403 `no_access`，不發憑證；整個人被停用的也一樣。
- 身分與權限照電子郵件，但第一次登入時另外記下 Google 帳號的身分編號（`sub`），之後要對得上才放行：同一個地址可能換了人（Google 帳號刪除後被別人重建、公司網域換手），新的持有人不能繼承分享或擁有者的身分。真的是同一個人換了帳號時，擁有者在阿舍雲管理的人員頁按「重設 Google 帳號」。
- 換擁有者的電子郵件時，新、舊兩個地址的登入憑證都收回：新地址原本登入的裝置會突然變成擁有者，舊地址的會降成一般人，兩邊都重新登入比較清楚。
- 權限不靠登入憑證：每個請求都現查分享與人員是否停用，收回權限下一個請求就生效。
- 抓 Google 公開憑證的那一段不用 google-auth 附的 requests，改用標準函式庫的 urllib：requests 用自帶的憑證包（certifi），不讀 Windows 的憑證庫；防毒軟體檢查 HTTPS 時換上的憑證只在 Windows 的憑證庫裡，用 certifi 會驗證失敗。Python 的 `ssl` 在 Windows 上會讀系統的憑證庫。公開憑證照回應的 Cache-Control 快取（最多 6 小時），鎖只包住讀寫快取的那一小段，不包住網路請求。

### 分享與連結

- 擁有者（設定裡的 Google 帳號）看得到、改得了全部，也只有擁有者能管理分享與連結、從垃圾桶救回。網頁與 App 上，擁有者的起點叫「阿舍雲端硬碟」。
- 被分享的人只能用「某一筆分享＋底下的相對路徑」定址，寫不出分享範圍以外的路徑，連上層資料夾的名字都看不到。權限往下繼承；同一個人有好幾筆分享涵蓋同一個位置時取最高的。檢視＝清單、預覽、下載；編輯＝在分享的範圍裡做所有檔案操作：上傳（上傳資料夾時順便建子資料夾）、覆蓋、建資料夾、改名、移動、刪除（進垃圾桶）。分享的起點本身不能刪除、改名或搬走（回 403 `share_root`），移動只在同一筆分享裡；不能再分享。被分享的人改名時一樣不能改成只有擁有者能放的種類（捷徑、程式等）。
- 三層，跟分享一樣是對某個檔案或資料夾設，資料夾往下涵蓋裡面的東西：
  - **公開**：有連結就能看，不用登入，一定只能檢視、下載（可以編輯的公開連結在升級到 0.3.0 時降成檢視，`links.downgraded_at` 記下時間、活動紀錄記一筆 `link_downgraded`）。
  - **不公開**：要有連結、而且用任何 Google 帳號登入才能看。沒有連結的人登入了也看不到：從不公開連結進來的登入（`POST /web/v1/auth/login` 帶 `link`）即使那個帳號沒有被分享任何東西也能成功，但發的登入憑證只看得到那條連結。請求同時帶連結（`X-Arthur-Link`）與登入憑證；沒登入回 401 `login_required`。每次被打開都記下是誰（`link_open`，actor 是 `link:<編號>:<信箱>`），第一次登入另記一筆 `first_login`；管理入口的 `GET /admin/v1/links/<編號>/visitors` 列出誰打開過。
  - **隱私**：只有被分享的人（上一項的分享）。被分享的人經由連結進來時，取分享與連結兩者較高的權限；那時不受連結的資料夾上限限制。
  - 授權仍然只經過 `Access.authorize`；停用的帳號經由連結也擋。
- 不公開的資料夾連結可以設成「編輯」（跟可以編輯的被分享的人一樣：上傳、覆蓋、建資料夾、改名、移動、刪除，連結的起點本身不能刪除、改名或搬走），這時一定要設資料夾的上限（10 MB 到 1000 GB）：那個資料夾現在的總大小，加上原本在那裡、現在在垃圾桶的項目，都算在內，不然拿到連結的人可以一直上傳再刪除，把垃圾桶塞滿整個阿舍雲的空間；擁有者清掉垃圾桶就空出來。上傳前與上傳時各查一次，正在傳的先算進去，同時好幾個上傳也不會一起超過。檢查的是涵蓋那個位置的每一條可以編輯的連結：同一個資料夾開兩條連結、或資料夾裡面又開一條上限比較大的連結，每一條的上限都要守住，換一條連結繞不過去。資料夾的用量算一次要整個走過資料夾，所以照資料夾記下來 60 秒，經過阿舍雲的上傳即時加上去，移動、救回、清垃圾桶之後重算；走資料夾不在全服務共用的鎖裡做。資料夾在檔案總管裡改名或搬走後，舊位置的垃圾不再算進來。網址帶 256 位元的隨機碼（放在網頁網址的 `#` 後面，不會送到 GitHub），預設 30 天到期。資料庫裡只存隨機碼的 SHA-256（查詢用）與用 Windows DPAPI 加密過的隨機碼（阿舍雲管理顯示網址用，只有這台電腦的這個 Windows 使用者解得開）：資料庫或備份被複製走，裡面的連結不能直接用。在別台電腦或用別的使用者還原備份時，連結照樣能用，只是阿舍雲管理顯示不出網址，要再傳給別人就重新建一條；「最後被打開的時間」最多每分鐘寫一次。
- 網頁入口的每一條路由都經過同一個授權函式（`Access.authorize`）。
- 分享與連結記的是「路徑＋當時那個項目的身分」。路徑上的東西不見了、或換成另一個，就自動停用並在阿舍雲管理標出來，不會默默套到後來新建的同名資料夾上：
  - 資料夾：嚴格比對 NTFS 的檔案編號（改名、搬動都不變，刪掉再建同名的就不同）。
  - 單一檔案：只要那個位置還是一個檔案就算。實測（NTFS）：暫存檔＋`os.replace`（阿舍雲自己的覆蓋也是）、暫存檔＋`ReplaceFileW`（Office 一類）、刪舊檔再改名，三種常見的存檔方式都會換掉檔案編號；嚴格比對的話，對方每存一次檔分享就失效。
- 經過阿舍雲（阿舍雲管理、網頁）的改名與移動，分享與連結會跟著改路徑。直接在檔案總管改名或搬動的也會跟著走（資料庫版本 9，`identity.py`）：分享、連結與項目的網址代號都記了 NTFS 的檔案編號，路徑上找不到原本那個項目時，用 `OpenFileById` 照編號找到它現在的位置（還在雲端資料夾裡、不在 `.arthur-drive\` 底下、種類一樣）就改路徑，底下的分享、連結、代號照前綴一起改，在一個交易裡，活動紀錄記 `share_followed`／`link_followed`。服務在跑時，監看到改名就馬上處理；服務沒在跑時改的，啟動時把分享與連結整個驗一次，網址代號在用到時才找。找不到（刪掉、丟進資源回收筒、搬出雲端資料夾）才停用，已經停用的不會自動救回。判斷「還是同一個」：資料夾要路徑在、檔案編號一樣（原位置又建了同名的新資料夾，會去找舊的）；檔案只看路徑上還是一個檔案，並順手更新記下的編號，因為 Word、Excel、記事本等存檔都會換成新的檔案編號（實測）。監看到的「改名」只在舊路徑不在了、新路徑在的時候才跟（存檔的「寫暫存檔→改名」不會讓分享跟著暫存檔走）；監看猜的「跨資料夾搬動」還要新位置的編號對得上才跟。不是 Windows／NTFS 時（例如在 Mac 上跑測試），找不到就照舊停用。

- 網址代表「哪個項目」，不代表「給誰」（跟 Google 雲端一樣）：`<網頁網址>#item=<代號>`。代號是 16 位元組的隨機碼（22 字），一個項目一個、誰複製都一樣，存在 `items` 表（代號、路徑、種類、檔案編號）。代號不是秘密：打開還要登入、照每個人自己的權限算。`GET /web/v1/items/<代號>` 替登入的人換成 `{space, path, kind, role}`：擁有者是 `drive`＋完整路徑；被分享的人挑涵蓋它的分享裡最上層的那一筆當空間（路徑列從自己看得到的最上層開始，不會露出範圍外的名稱），權限照舊取最高。不存在、不見了、在垃圾桶（連擁有者也一樣）、沒有權限，一律同一個 404 `item_not_found` 與同一句話「找不到這個項目，或你目前登入的帳號沒有權限」；經由連結的請求不能用。資料夾清單的回應多帶目前位置的 `item`（登入的人才有），網頁的網址列一律顯示它，可以隨時直接複製；檔案的代號用 `POST /web/v1/spaces/<空間>/item/<路徑>` 拿（網頁的「複製網址」）。阿舍雲管理複製的分享網址也是那個項目的 `#item=`（`share_dict` 的 `url`；停用的分享退回舊格式），檔案頁的「複製網址」用 `POST /admin/v1/items`。
- 舊的分享網址 `<網頁網址>#space=s<分享編號>` 照樣能用：那一筆的成員直接打開；其他人（擁有者、或有上層資料夾的人）網頁向 `GET /web/v1/shares/<編號>/location` 問，照那一筆分享現在的位置、用自己的權限找要從哪裡打開，沒權限就是同一句「找不到」。打開後網址列換成 `#item=`。對方還沒登入時網址留著，登入後照它打開。
- 檢查頁的「機器名稱」：名稱的第一段不含這台電腦的名稱與 Windows 的使用者名稱時是 ✓（仍附「會被公開記錄在憑證透明度紀錄裡」的說明），含的話才是 !。檢查頁連一次公開入口、向 Google 拿公開憑證時，HTTPS 在 Windows 上只信任憑證庫的 ROOT 區（`tls.py`，原因見用戶端模組的 README）。

- 同一個項目、同一個權限的分享是一筆（資料庫版本 7 的 `shares.group_id`），對象可以有好幾個人、共用一條網址；檢視與編輯是兩筆（網址現在是項目的 `#item=`，兩筆一樣；舊的 `#space=s<組的編號>` 照樣能用）。每個人仍是一列：收回一個人、停用一個人的帳號只影響他；移除最後一個人＝整筆不見。同一個人對同一個項目只會在一個權限裡，改權限＝移到另一個權限的那一筆。組的編號照計數器發、不重用（舊網址不會打開新的分享）。升級時把同項目、同權限、同項目身分的列合成一組。管理入口的 `GET /admin/v1/shares` 多了 `groups`（一筆一項、成員照名字排序、`members_text`）。一次加好幾個人用 `POST /admin/v1/shares/batch`：`emails` 是用半形逗號分隔的信箱（前後的空白、換行都接受），`dry_run` 時只回傳會怎樣（`added`、`moved`（已經在另一個權限裡，會改權限）、`invalid`、`duplicates`、`already`），正式送出時全部檢查過才在一個交易裡寫入，活動紀錄每個人一筆，中途失敗就整批都不寫。
- 人員的名字：擁有者可以替每個人設名字（`PATCH /admin/v1/people/<信箱>`，`people.display_name`）。顯示的順序是擁有者設的名字 > Google 登入時拿到的名字 > 信箱；管理入口回傳的分享、人員、連結的「誰打開過」、活動紀錄（`actor_name`）、檔案清單的 `share_names` 都附上這個名字。

### 路徑安全層：先解析，再檢查，不用框架的 safe_join

所有入口收到的路徑都經過 `core/paths.py` 才碰得到磁碟：

- 先照 Windows 的命名規則逐段檢查：拒絕 `..`、絕對路徑、磁碟代號、UNC、裝置名稱（`CON`、`NUL` 等，連 `CON.txt` 這種帶副檔名的寫法也算）、`:`（替代資料流）、結尾的句點與空白、連續的斜線（`a//b`）。
- 再從雲端資料夾的根目錄一段一段往下走，確認每一段都不是連結（symlink、junction 等 reparse point），也不是服務自己用的 `.arthur-drive`。8.3 短檔名與大小寫的差異，都以實際走到的結果為準。
- 規則比 Windows 本身還嚴：寧可拒絕少數合法但怪異的名稱，也不讓同一個位置有兩種寫法。用檔案總管建立、但 API 定址不到的名稱（例如結尾是句點），列資料夾時不列出來。

不用 Werkzeug 的 `safe_join`：它在 Windows 上連續被找到繞過的方法——[UNC 路徑](https://advisories.gitlab.com/pypi/werkzeug/CVE-2024-49766/)、[裝置名稱](https://advisories.gitlab.com/pypi/werkzeug/CVE-2025-66221/)、[帶副檔名的裝置名稱](https://advisories.gitlab.com/pypi/werkzeug/CVE-2026-21860/)、[多段路徑](https://advisories.gitlab.com/pypi/werkzeug/CVE-2026-27199/)，Werkzeug 因此鎖在 3.1.6 以上。檔案服務 FileBrowser 在 2026 年也出過[先檢查才正規化](https://www.rapid7.com/db/vulnerabilities/cve-2026-48777/)、[連續斜線繞過規則](https://feedly.com/cve/CVE-2026-25890)、[公開分享的 API 不用登入就能刪檔](https://osv.dev/vulnerability/CVE-2026-44542)、[跟著連結跑出範圍](https://advisories.gitlab.com/golang/github.com/filebrowser/filebrowser/v2/CVE-2026-54094/)的弱點。這些案例都寫成了測試。Flask 預設會把連續的斜線合併後轉址，這裡關掉（`merge_slashes = False`），讓 `a//b` 直接被拒絕。

### 存檔：暫存 → 核對 → 原子改名，覆蓋時舊檔先進垃圾桶

- 上傳的內容串流寫進 `.arthur-drive\tmp`，核對大小與 SHA-256（用戶端在 `X-Arthur-Sha256` 標頭給；網頁不給，服務自己算）之後，才原子改名到正式位置。正式位置永遠只有完整的檔案；上傳到一半斷線，暫存檔馬上刪掉，服務被砍掉的話下次啟動時清掉。rclone 的使用者回報過 [`.partial` 檔出現在正式位置](https://forum.rclone.org/t/copy-files-to-sftp-without-partial-files/45107)、[改名時撞到同名檔](https://forum.rclone.org/t/error-renaming-partial-file-if-its-file-already-exists-on-remote/52667/4)，這裡由 host 自己處理暫存與改名。
- 覆蓋時先替舊檔在垃圾桶建一個硬連結，再把新檔原子地換上去，中間沒有「檔案不見」的空檔。建不了硬連結時改用搬移。
- 踩到的坑：`os.replace`（MoveFileExW）在目標檔正被讀取時回「存取被拒」，即使讀的一方允許刪除也一樣；也就是有人正在下載時，那個檔案蓋不掉。改成遇到這個錯誤時用 POSIX 語意的改名（`FileRenameInfoEx`，Windows 10 1809 起、NTFS）再試：名稱立刻換成新檔，已經開著的下載繼續讀到舊的內容。Rust 標準函式庫的 `fs::rename` 在 Windows 上遇到同樣的錯誤也是這樣重試。
- 下載開檔時允許別人同時改名與刪除（`FILE_SHARE_DELETE`）。Python 內建的 `open()` 不允許，下載中的檔案就會擋住覆蓋與刪除。
- 內容相同的上傳不再傳一次：上傳前的檢查發現大小與 SHA-256 都一樣就回「skip」。檢查碼算過一次會存在資料庫裡，檔案的大小與修改時間沒變就直接用。
- 同一個位置的寫入一次一個，但鎖只在「提交」那一小段（搬檔、改名、寫資料庫）持有；接收內容的整段期間不持有，不然一條慢吞吞的連線會擋住同一個位置的所有操作。垃圾桶的「救回」與「到期清除」也用垃圾桶項目的編號互相鎖住。

### 上傳分兩步，被拒絕的請求不收內容

- 先 `POST /api/v1/uploads` 送路徑、大小、SHA-256，服務檢查位置衝突、空間上限、硬碟剩餘空間，回「upload」或「skip」。這個請求很小，被拒絕也不浪費。
- 再 `PUT /api/v1/content/<路徑>` 送內容。PUT 在讀內容之前會再檢查一次；被拒絕時回 `Connection: close`，不把整包收完。不接受 chunked 上傳（回 411）：不知道大小就沒辦法先查空間。
- 選 cheroot 而不是 Waitress：Waitress 會先把整個請求收下來才交給程式（[Flask 文件](https://flask.palletsprojects.com/en/stable/deploying/waitress/)原文："full request data is always buffered"），被拒絕的大檔也會被白白收完。cheroot 把內容串流交給程式，可以先驗身分、先查空間再讀。
- 踩到的坑：cheroot 在送出回應之前，會把請求裡還沒讀的內容整個讀掉（免得同一條連線上的下一個請求讀到殘留的資料），只有它自己決定關閉連線時（例如 413）才跳過；應用程式自己加的 `Connection: close` 不會讓它跳過，被拒絕的大檔還是會被收完。`server.py` 的 `CloseAwareGateway` 在應用程式回 `Connection: close` 時告訴 cheroot 這條連線要關。`test_plain_cheroot_waits_for_the_body` 記錄著 cheroot 原本的行為：哪天這個測試開始失敗，表示 cheroot 自己會照 `Connection: close` 處理了，就可以拿掉這一層。

### 可以接續的上傳（App 用）

App 傳大檔時網路常會斷，所以網頁入口另外有一套可以接續的上傳，照 [tus 1.0](https://tus.io/protocols/resumable-upload) 的 core 加 creation（只做這個子集，開上傳時另外帶阿舍雲自己的欄位）：

| 請求 | 用途 |
| --- | --- |
| `POST /web/v1/spaces/<空間>/resumable` | 開一個上傳：`path`、`size`、`sha256`（一定要給）、`overwrite`。檢查跟一般上傳一樣（權限、類型、大小限制、資料夾上限、空間），通過就先預留這個大小。回應帶編號與 `Upload-Offset: 0`。 |
| `HEAD`／`GET /web/v1/resumable/<編號>` | 問收到哪裡（`Upload-Offset`、`Upload-Length`）。 |
| `PATCH /web/v1/resumable/<編號>` | 從 `Upload-Offset` 接著送，`Content-Type: application/offset+octet-stream`，一定要帶 `Content-Length`。位置對不上回 409 `offset_mismatch`。送到最後一個 byte 時核對 SHA-256、存進正式位置（同一套暫存→核對→改名），回應帶 `done` 與結果。 |
| `DELETE /web/v1/resumable/<編號>` | 放棄，刪掉收到的部分、放掉預留。那一刻正在收內容的話也馬上成功：先標成取消，那一段收完或斷掉時才刪、才放掉預留。 |

- 收到一半的內容放在 `.arthur-drive\uploads`（`<編號>.part` 加一份 `<編號>.json`），連線斷掉也留著，服務重新啟動後照樣接得上。7 天沒有再送的，維護工作會刪掉並放掉預留；開了之後一個 byte 都沒送到的，24 小時就刪掉（開新的上傳時也會先清一次過期的）。每個人最多同時 50 個（超過回 429 `too_many_uploads`）；擁有者以外的人，還沒傳完的加起來最多是「別人上傳的單檔上限」的 2 倍（超過回 429 `pending_too_large`）：開上傳就預留整個大小，不限的話只開不送就能把空間占住。最後一段送完、存進去之前，跟一般上傳一樣再驗一次登入、帳號停用與權限；被擋下時收到的內容留著，重新登入後送一段空的就存好。
- 只有開這個上傳的那個身分（同一個帳號；經由連結時還要同一條連結）能接著送或放棄；每次 `PATCH` 都重新檢查權限：傳到一半分享被收回、連結被停用，就送不下去。
- 預留算進空間上限，不會傳到最後才發現放不下。

### 縮圖與打包下載（網頁與 App 用）

| 請求 | 用途 |
| --- | --- |
| `GET /web/v1/spaces/<空間>/thumbnail/<路徑>` | 圖片的縮圖：WebP，長邊 320px。`ETag` 跟著原檔的大小與修改時間，帶 `If-None-Match` 對得上回 304；做不出來（不是圖片、太大、壞檔）回 415 `no_thumbnail`。不記活動紀錄。 |
| `POST /web/v1/spaces/<空間>/archives` | 把 `base` 底下的 `names` 打包成 zip：先算總大小，超過「網頁打包下載的上限」回 413 `archive_too_large`（帶 `limit`、`size`），空間不夠回 `disk_full`，自己已經有一份在打包回 409 `archive_busy`；通過回 202 與編號，在背景打包。 |
| `GET /web/v1/archives/<編號>` | 打包的進度：`state`（`building`、`ready`、`failed`）、`done`、`total`。只有發起的人看得到。 |
| `POST /web/v1/archives/<編號>/ticket` | 做好之後換一次性下載票，檔名是 `<base 的名稱>.zip`（根目錄是 `阿舍雲.zip`）。下載完就刪掉暫存，記一筆 `download_archive`。 |

- 縮圖放在設定資料夾的 `thumbs\`，30 天沒用的刪掉，總共超過 500 MB 時從最久沒用的開始刪；硬碟空間低於下限時不存。超過一億像素的圖片不做（解開之前就先檢查）。
- 打包的暫存放在 `.arthur-drive\tmp\archives`，開始前先預留整個大小，跟上傳一樣算進硬碟剩餘空間的檢查。zip 裡的檔名用 UTF-8（有 UTF-8 旗標），超過 4 GB 的檔案用 ZIP64；已經壓縮過的格式（相片、影片、zip）直接存，不再壓。不跟著捷徑與連結走。

### 批次紀錄與強制更新

- 一次上傳整個資料夾、一次下載很多個檔案時，用戶端在每個請求帶 `X-Arthur-Batch: <UUID>` 與 `X-Arthur-Batch-Root: <整個路徑用 encodeURIComponent 編碼>`（網頁的 PUT、App 的可接續上傳、App 的下載票）。同一個人同一批合併成一筆 `upload_folder` 或 `download_batch`，路徑是批次的根，`detail` 帶 `count` 與 `size`。
- `min_app_version`（管理入口的設定，空白或 `x.y.z`）：User-Agent 是 `ArthurDriveApp/<版本>` 而且版本比它舊的請求回 426 `app_too_old`（帶 `min`）。`ping` 永遠不擋，而且帶這個值，App 據此提示更新。

### 空間上限：經手的即時加減，定期整個掃一次

- 範圍 100–1000 GB，預設 500 GB，只寫在 `core/rules.py` 一處；阿舍雲管理向服務問範圍來畫設定畫面，範圍外的值會被拒絕。其他可以調的數字也在那裡：硬碟至少要留的空間（預設 20 GB）、別人上傳的單檔上限（預設 1 GB）、垃圾桶保留天數（預設 0＝不自動清，由你自己清；升級時還是舊預設 30 天的改成 0）、兩個入口的埠號。
- 算進用量的：雲端資料夾裡所有檔案，包括垃圾桶與正在上傳的（先預留）。
- 服務經手的寫入與刪除即時加減；服務啟動、每個清醒時段開始、按「重新計算」時把整個資料夾掃一次，把你直接用檔案總管放進來的也算進去。
- 直接用檔案總管放進來的檔案不擋，也擋不住。超過上限只會讓之後經過阿舍雲的上傳被拒絕（507 `quota_exceeded`，在讀內容之前），不會自動刪任何東西，也不會為了騰空間清垃圾桶：不然有編輯權的人可以靠塞檔案把垃圾桶裡的東西擠掉。把上限調到比目前用量低也可以，效果一樣。
- 硬碟本身剩不到 20 GB 時也拒絕上傳（507 `disk_full`），免得把整顆硬碟塞滿。
- 掃一次要多久：在一顆傳統硬碟上掃 68,873 個檔案（72 GB），沒有快取時 24.2 秒，有快取時 1.0 秒。每次掃完都會在紀錄裡寫一行「用量掃描完成：N 個檔案，…，花了 X 秒」，資料夾變大之後看這一行就知道要多久。時段開始時的那次掃描，在這個規模下會在用戶端第一次再試（時段開始後 45 秒，±20%）之前跑完。

### 清醒時段：絕對時間的計時器，不輪詢

- 預設每天 09:00–24:00（這台電腦的本地時間），可以設好幾段，也可以跨過午夜（例如 22:00–02:00）。
- 時段內用 `SetThreadExecutionState`（`ES_SYSTEM_REQUIRED`）要求 Windows 不要睡，螢幕照樣會關；時段外放手，照你原本的電源設定睡。時段外只要電腦醒著，雲端一樣在。
- 有傳輸在進行時撐到傳完，傳完再多撐 60 秒：程式與網頁常常一個檔案接一個傳，中間的空檔也放手的話，每個檔案都會撐住、放手各一次。一段連續的傳輸最多撐 2 小時，免得一條卡住的連線讓電腦永遠睡不著。
- 時段開始時用可喚醒的計時器（[`SetWaitableTimer`](https://learn.microsoft.com/windows/win32/api/synchapi/nf-synchapi-setwaitabletimer)，絕對時間，`fResume=TRUE`）把電腦從睡眠叫醒。被計時器叫醒、沒有人在用的電腦，Windows 很快會讓它再睡回去（[System Wake-up Events](https://learn.microsoft.com/en-ie/Windows/Win32/power/system-wake-up-events)），所以服務一醒來就先撐住。
- 用絕對時間，不用相對的逾時：電腦睡著的時間不算在相對逾時裡，醒來後會晚判斷。「下一次叫醒」與「下一次重新判斷」（時段結束、手動延長到期）各用一個絕對時間的計時器。
- `SetThreadExecutionState` 的設定跟著呼叫的執行緒走，執行緒結束就失效，所以全部交給一條常駐的執行緒呼叫。
- 改了時段或手動設定（保持清醒到幾點、現在可以睡了）之後，管理入口叫醒那條執行緒重新判斷，不輪詢。
- 不做遠端喚醒：Tailscale 叫不醒睡著的電腦，Wake-on-LAN 需要同一個區域網路裡一直開著的另一台裝置（[Tailscale 的 UpSnap 文章](https://tailscale.com/blog/wake-on-lan-tailscale-upsnap)）。所以用「每天固定一長段醒著」加上用戶端的本機佇列。

### 停止服務：每一種停法都要乾淨收尾

- 阿舍雲管理用管理入口的 `POST /admin/v1/shutdown` 停服務（`stop` 指令也是），等不到才強制結束。在終端機裡按 Ctrl+C 是 `KeyboardInterrupt`；Ctrl+Break 與 SIGTERM 走訊號處理函式。三種都走同一段收尾：關掉三個入口、停清醒管理、最多等維護工作 30 秒（它可能正在掃用量）；還沒結束的話，不在它底下關掉資料庫，留給行程結束時處理。
- 踩到的坑：Windows 上主執行緒卡在 `Event.wait()` 時，等待中收不到 Ctrl+C 與 Ctrl+Break，要等它自己醒來才處理（[CPython gh-74157](https://github.com/python/cpython/issues/74157)）。原本主執行緒一直等到被叫醒，端對端測試送出 Ctrl+Break 之後 15 秒服務都沒有結束。改成每秒醒來一次，實測按下 Ctrl+C 之後 0.61 秒結束。
- 怎麼測：測試開一個新的隱藏主控台，在裡面執行服務，等它印出埠號、再閒置 2.5 秒，才像使用者一樣在那個主控台按 Ctrl+C。剛印出埠號就按的話，主執行緒還在跑啟動的程式，馬上就處理得到，測不出問題；不用整數秒是因為服務每秒醒來一次，整數秒會剛好按在它醒來的時候。

### 下載：傳完之前撐住不睡

- 支援 Range 與條件式請求（ETag、Last-Modified），用戶端斷線後可以從中斷處接著下載。
- 檔案回應一律帶 `X-Content-Type-Options: nosniff`、`Content-Security-Policy: sandbox`，下載帶 `Content-Disposition: attachment`（[web.dev：安全地提供使用者上傳的內容](https://web.dev/articles/securely-hosting-user-data)）。
- 下載中撐住不睡，回應結束時放手。踩到的坑：Werkzeug 的 `direct_passthrough=True` 回應（有效率的檔案串流都用它）會把內容原樣交給伺服器，而伺服器只呼叫它拿到的那個物件的 `close()`（[PEP 3333](https://peps.python.org/pep-3333/)），用 `call_on_close` 登記的收尾函式不會被呼叫。結果是真的有傳內容的下載（200、206）結束後，傳輸計數永遠不會歸零，電腦就一直撐著不睡；HEAD 與 304 卻正常（Werkzeug 對這幾種回應另外包了一層），只測 HEAD 或條件式請求會以為沒事。改成把收尾函式掛在內容本身（`ClosingIterator`）上，並測過每一種結束方式：完整下載、Range、304、HEAD、下載到一半斷線。

### 資料庫：服務幾乎是唯一寫入的行程

- SQLite 的 WAL 模式讓讀寫互不阻擋；寫入用 `BEGIN IMMEDIATE` 先拿寫入鎖，忙碌時最多等 10 秒。管理工作都經過管理入口，只有服務沒在執行時的 `setup` 與 `status` 會自己開資料庫。
- 踩到的坑：好幾個行程同時第一次開同一個新資料庫時，切換到 WAL 的那一步遇到別人正拿著寫入鎖會立刻失敗，不會等：SQLite 判斷等待可能造成死結時，不呼叫忙碌處理函式，直接回 SQLITE_BUSY（[SQLite 文件](https://www.sqlite.org/c3ref/busy_handler.html)）。實測 6 個行程同時開，120 次裡失敗 23 次。改成在逾時之前重試切換、建立資料表放在同一個交易裡之後，120 次 0 次失敗。
- 資料庫的版本比程式新時拒絕開啟，不去動它。
- 交易失敗時，只在交易還沒被 SQLite 自己結束時才 ROLLBACK，免得另一個錯誤蓋掉原本的錯誤；COMMIT 失敗（例如延後檢查的外鍵）時把交易收掉，連線還能繼續用。

### 資料庫的備份：資料庫被清空時救得回來

- 為什麼要：雲端的檔案在雲端資料夾裡，但雲端資料夾的位置、程式的金鑰（雜湊）、分享、連結、人員都只記在資料庫裡。資料庫一旦被清空或換掉，服務就會當成第一次啟動，要你重新選資料夾，金鑰、分享、連結全部失效。實際遇過一次「服務說還沒設定」：管理指令是從一個 MSIX 封裝的桌面 App 裡的終端機執行的，Windows 把那個 App 的 `%LocalAppData%` 虛擬化，`setup` 寫進的是只有那個 App 看得到的副本，服務讀的真正的資料庫根本沒改到（見已知限制）。
- 做法（`backup.py`）：在設定資料夾的 `backups\` 存兩種備份。`latest.db` 在管理入口上每次改了設定、程式、清醒時段、分享、人員、登入憑證、連結之後存（檔案操作、垃圾桶不算：檔案本身在雲端資料夾裡）；服務啟動、停止，以及服務沒在執行時的 `setup` 也存。`daily-日期.db` 每天第一次有機會時存一份，留最近 7 天。
- 用 SQLite 的備份 API 複製，拿到的是一致的快照，服務不用停；備份檔用一般的日誌模式，單一個檔案就是全部。
- 資料庫裡沒有雲端資料夾的位置時不存：被清空的資料庫不能把好的備份蓋掉。
- 被清空後重新設定過的資料庫也不能蓋掉：每個資料庫建立時產生一個 `db_id`（記在 `meta` 資料表，從備份還原時跟著換掉），`latest.db` 是另一個 `db_id` 存的就改名成 `kept-<時間>.db` 留著（留最近 5 份），也列在可以還原的備份裡。阿舍雲管理在設定頁有備份可以還原時按「開始」，會先問「確定不還原」（預設取消）。
- 還原較新版留下的備份：先檢查備份的資料庫版本才寫入，不會寫進去之後才發現版本不合。
- 還原：服務啟動時資料庫裡沒有雲端資料夾的位置、但有備份，管理入口的總覽會列出可以還原的備份（`restore_candidates`），阿舍雲管理在選資料夾的畫面上提供「從備份還原」（`POST /admin/v1/restore`）。只在資料庫裡沒有設定時提供，不會蓋掉正在用的設定；只接受列得出來的備份名稱，不接受路徑。

### 雲端資料夾的備份：另一顆硬碟上的一份

- 為什麼：雲端資料夾只在一顆硬碟上。硬碟壞掉、誤刪、被分享的人亂刪時，要有另一份。
- 做法（`folder_backup.py`）：在阿舍雲管理的「備份」頁設定備份位置（例如另一顆硬碟上的資料夾）與週期（1 到 168 小時，預設 1 小時）。**預設關閉**，打開時一定要有備份位置；位置不存在就建立，但上一層一定要在（外接硬碟沒接上時不在別處亂建）。
- 只複製改過的檔案：備份裡沒有、或大小、修改時間跟雲端資料夾的不一樣才複製，修改時間跟著複製過去，下一輪才比得出沒改過。每一輪開始時在備份位置試寫一個暫存檔，看記不記得住精確的修改時間：記得住（NTFS）就照精確的時間比，2 秒內同樣大小再存一次的也會再複製；記不住（FAT／exFAT 只記到 2 秒）就容許 2 秒誤差。複製途中來源又被改了，備份那一份的修改時間會往前調一小時，下一輪一定再複製。底層是自己用 Python 複製（先寫暫存檔、再換成正式的名字），跟 robocopy 的 `/XO` 同一個判斷。
- 刻意的取捨（擁有者決定的）：**雲端資料夾裡刪掉的東西，備份裡留著不刪**，誤刪或被亂刪時救得回來，代價是備份會越來越大，要偶爾自己清；**檔案改過時直接覆蓋**，不留舊版本。雲端資料夾裡同一個名字從檔案換成資料夾（或反過來）時，備份裡舊的那個改名成「名稱 (備份時被取代 <時間>)」留著。
- 什麼時候備份：監看（檔案總管的改動、監看漏掉的期間）與存放（經過阿舍雲的上傳、搬移、刪除、救回）一有改動就標「有改動」；每隔一個週期看一次，有改動才整個比對、複製一輪。沒有改動的那一輪不碰磁碟。服務剛啟動時不知道停著的期間改了什麼，一律當成有改動。不用 NTFS 的變更日誌（USN journal）是因為讀它要系統管理員權限，服務是用一般使用者的身分跑的。
- 備份位置裡有兩個資料夾：`雲端資料夾\`（雲端資料夾的內容，服務自己用的 `.arthur-drive\` 不備份：垃圾桶裡的東西本來就是刪掉的，備份又不跟著刪）與 `資料庫備份\`（設定資料夾 `backups\` 裡的資料庫備份，救回檔案時分享與連結的設定也在）。
- 一輪備份撐住電腦不睡（跟傳輸一樣，一段最多 2 小時）；不為了備份叫醒電腦。被其他程式鎖住、讀不到的檔案記進失敗清單（最多 50 個），下一輪再試；備份位置不見了或空間不夠，整輪停下來並寫明原因。一輪有複製或失敗時寫一筆活動紀錄（`folder_backup`），沒事的那一輪不寫。
- 備份位置不能在雲端資料夾裡面、不能包含雲端資料夾、不能跟設定資料夾重疊；跟雲端資料夾在同一個磁碟代號上時，阿舍雲管理會提醒（硬碟壞掉時兩份一起不見）。
- 前例：Windows 的「檔案歷程記錄」也是固定週期（預設每小時）只複製改過的檔案（[微軟說明](https://learn.microsoft.com/en-us/training/modules/employ-file-recovery-windows-client/3-explain-file-history)）；它保留舊版本，這裡照擁有者的決定不保留。
- 管理入口：`GET /admin/v1/backup`（設定、狀態、進度、上一輪的結果）、`PUT /admin/v1/backup`（`enabled`、`folder`、`interval_hours`）、`POST /admin/v1/backup/run`（立即備份一輪）。

### 活動紀錄

- 記下來的：上傳、刪除、建資料夾、改名、移動、救回、清除；下載與預覽（只記真的送出內容的；HEAD、304 不記，從中斷處續傳另記一筆）；網頁登入、連結被打開；被拒絕的請求；管理入口上的每一個變更（設定、程式、分享、連結、人員、清醒時段）。留 90 天，在阿舍雲管理的「紀錄」頁或 `arthur-drive-host events` 看。
- 從 App 來的請求（User-Agent 是 `ArthurDriveApp/<版本> (<Android|Windows|macOS|iOS> …)`），紀錄另外帶 `via=app` 與作業系統，阿舍雲管理顯示成「（App・Android）」等；紀錄頁的「從外面來的」只看網頁、連結與 App 的操作。
- 為了不讓每個請求都寫磁碟：程式的「最後上線時間」最多每分鐘更新一次，登入憑證的「最後使用時間」最多每小時一次，連結的「最後被打開的時間」最多每分鐘一次；公開入口被拒絕的請求每分鐘最多記 30 筆。

### 檔案總管的改動也進活動紀錄

- 服務用 `ReadDirectoryChangesW`（`winapi.DirectoryChanges`，重疊 I/O，等的時候同時等停止的事件，沒事時不輪詢）監看整個雲端資料夾。新增、修改、改名、移動、刪除各記一筆，actor 一律是 `explorer`（阿舍雲管理顯示成「你（在檔案總管）」）：能直接動這個資料夾的只有這台電腦上的你。阿舍雲管理的紀錄頁可以「只看檔案總管」。
- 服務自己的寫入不重複記：上傳、搬移、垃圾桶、建資料夾在動手前登記（`OwnWrites.claim`，10 秒內有效），監看收到時對掉；`.arthur-drive` 整個略過。
- 同一個位置 2 秒內的事件合併（`explorer.ChangeAggregator`，純計算、有測試）：存檔軟體常見的「寫暫存檔→刪舊檔→暫存檔改名」記成一筆「修改」，暫存檔本身不記；跨資料夾的搬動（Windows 回報成一邊刪除、一邊新增）同一批裡名稱相同的配成「移動」；資料夾底下的項目併進資料夾那一筆，同一個資料夾一批超過 20 筆記成「新增 N 個項目」。
- 看不到的時候照實記一筆「這段期間的改動沒有記到」（`explorer_missed`）：緩衝區溢位、服務沒在跑（關機、服務停了；從上次停止監看的時間算到這次開始）、監看出錯。檔案總管的改動也讓資料夾上限的用量重算。

### 垃圾桶：檔案總管刪的也留一份

- 經過阿舍雲刪的（網頁、程式、阿舍雲管理、被蓋掉的舊版本）進阿舍雲的垃圾桶。在檔案總管刪的照樣進 Windows 的資源回收筒，服務另外**複製**一份進阿舍雲的垃圾桶（`recycle.RecycleKeeper`）：救回一律從阿舍雲的垃圾桶，阿舍雲的手不伸到自己的範圍外。
- 怎麼找到內容：監看收到檔案總管的刪除後交給留複本的執行緒（佇列，沒事時在佇列上等，不輪詢；複製大資料夾不會卡住監看）。它到雲端資料夾所在磁碟的 `$Recycle.Bin\<使用者的 SID>` 找同一個原本位置、刪除時間跟監看收到的時間差 10 分鐘以內最接近的那一對 `$I`／`$R`（`$I` 讀版本 1、2 的格式，`$I` 裡沒有能跟監看事件對上的編號，只能照位置＋時間），資源回收筒還沒寫好時每 2 秒再找一次、最多 3 次。資料夾整個複製。
- 資源回收筒只讀：不改名、不刪、不清，也不從那裡救回。複製先寫到暫存區，完成後才改名進垃圾桶，垃圾桶紀錄的刪除時間用 `$I` 記的時間、誰刪的是 `explorer`。同一個 `$I` 不會複製兩次。
- 找不到就不留複本、不另外提示：Shift+Delete、太大直接永久刪除、服務沒在跑的時候刪的，本來就不在資源回收筒裡。硬碟剩下的空間扣掉複本會低於「至少保留」時也不留。複本算進空間上限（垃圾桶本來就算）：檔案總管的刪除本來就沒有從記下的用量減掉（要等重新計算），所以留複本時也不加，合起來剛好；不因為超過上限而不留。
- 救回（`POST /admin/v1/deleted/restore`，清單是 `GET /admin/v1/deleted`）：上層資料夾不見了自動重建；原位置已經有同名的回 409 `exists`，附建議的新名稱（`suggested_name`，例如「報告 (救回).docx」），帶 `rename: true` 再送一次就用那個名稱救回；垃圾桶裡已經清掉的回 410 `gone`。
- 從活動紀錄救（`POST /admin/v1/events/<編號>/restore`）：經過阿舍雲的刪除與覆蓋照紀錄裡的垃圾桶編號找；檔案總管的刪除找同一個位置、刪除時間差 10 分鐘以內的複本，沒有就說明可能的原因（Shift+Delete、太大直接永久刪除、垃圾桶清掉了）。檔案總管一次刪很多個（`delete_many`）的那一筆要到「垃圾桶」頁一項一項救。
- 垃圾桶預設不自動清（使用者的決定），仍然算進空間上限：不然有編輯權的人可以一直上傳再刪除塞爆硬碟。

### 檔案的類型名稱

- 清單（`list_dir`、`describe`）的每一項多了 `type_name`：資料夾是「資料夾」，檔案是 Windows 檔案總管「類型」欄的那個字（`SHGetFileInfoW` 加 `SHGFI_USEFILEATTRIBUTES | SHGFI_TYPENAME`，只看副檔名、不讀檔案，照副檔名快取），沒有副檔名是「檔案」，沒有登記的副檔名照檔案總管寫成「XYZ 檔案」。網頁與阿舍雲管理顯示的是同一個字，三個入口的清單都有（用戶端模組不用它）。

### 打包成執行檔

- 用 PyInstaller 打成一個資料夾（onedir），不打成單一檔案（onefile）：單一檔案每次啟動都要把整包解壓到暫存資料夾，啟動慢、防毒每次重掃，被強制結束時暫存資料夾也不會清掉，而這個服務一直開著、當掉時還會被重新啟動。
- 主控台程式：阿舍雲管理從標準輸出讀交接的那幾行（啟動時不顯示主控台視窗）。
- 開 UTF-8 模式（等於 `python -X utf8`，開發時也這樣跑）：雲端資料夾的路徑、檔名、紀錄都可能有中文；不開的話，沒指定編碼的 `open()` 與子行程的輸出照系統字碼頁（繁體中文的 Windows 是 cp950）讀寫。
- 不用 UPX 壓縮：省下的空間不多，壓縮過的執行檔更容易被防毒誤判。
- 檔案內容（工作管理員顯示的「阿舍雲服務」）與版本號寫進執行檔，版本號從 `arthur_drive_host/__init__.py` 讀，跟服務自己回報的一定相同。圖示跟阿舍雲管理同一個，在 `packaging\arthur-drive-host.ico` 放一份（之後各自是獨立的 repo，不能去讀阿舍雲管理的檔案）。
- `packaging\smoke_test.py`：用臨時的設定資料夾（路徑故意有中文）啟動打包好的執行檔，跟阿舍雲管理一樣用環境變數給權杖、從標準輸出讀埠號、用管理入口停掉，確認三個入口都起得來、停得下來。剛打包好的執行檔第一次啟動時防毒可能先整個掃過，啟動逾時給 180 秒。
- 完整的檢查是拿打包好的執行檔跑端對端測試（設 `ARTHUR_DRIVE_TEST_HOST_EXE`，見架設 SOP）。安裝檔由阿舍雲管理的打包程序產生，它會先照 `requirements-build.txt` 同步 venv（PyInstaller 打包的是 venv 裡裝的版本，不是 requirements 檔寫的）、打包、跑冒煙測試，再放進安裝檔。

### 參考的他人經驗

| 出處 | 他們遇到／學到的 | 這裡怎麼用 |
|---|---|---|
| [shettyhari/Personal-cloud-storage](https://github.com/shettyhari/Personal-cloud-storage) | Windows 電腦＋Python 服務＋`tailscale serve`：只綁 127.0.0.1 就不用開防火牆；電腦睡著時雲端就是離線，介面要照實說 | 同樣的拓撲；用戶端與網頁把離線當成明確的狀態 |
| [talawyd/personal-nas-setup](https://github.com/talawyd/personal-nas-setup) | 開裝置核准、兩步驟驗證、注意金鑰到期；連得上網路的備份會一起被毀 | 上線 SOP 關掉金鑰到期；提醒雲端資料夾沒有備援 |
| [Tailscale：UpSnap 做 Wake-on-LAN](https://tailscale.com/blog/wake-on-lan-tailscale-upsnap) | Tailscale 叫不醒睡著的電腦，要靠同一個區域網路裡一直開著的裝置 | 固定清醒時段＋用戶端排隊，不做遠端喚醒 |
| [Tailscale Funnel](https://tailscale.com/kb/1223/funnel)、[Serve](https://tailscale.com/kb/1312/serve) 文件 | 公開的埠只能是 443、8443、10000；`--bg` 重開機後還在；Funnel 的流量不帶身分標頭 | 公開入口 443、私人入口 8443；不信任身分標頭 |
| [tprynn](https://tprynn.github.io/2023/07/10/tailscale-funnel-scanning.html)、[Attack Research](https://www.attackresearch.com/post/private-until-it-isn-t-frictionless-exposure-via-tailscale-funnels) 的 Funnel 普查 | 主機名稱會進憑證透明度紀錄，數千個節點被列出來，有人整個目錄被看光 | 假設公開入口的網址人人知道：沒登入什麼都列不出來、全域次數上限、連結用猜不到的隨機碼、總開關；先改機器名稱；`doctor` 檢查私人入口沒有被開成 Funnel |
| Syncthing 的 [REST](https://docs.syncthing.net/dev/rest.html) 與 [FAQ](https://docs.syncthing.net/users/faq.html) | 本機的管理介面也要金鑰，並檢查 Host 標頭，擋掉惡意網頁借瀏覽器打本機 | 管理入口照做，另外拒絕帶 Origin 的請求 |
| [Google：驗證 ID token](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token) | ID token 約一小時過期，是證明「現在登入了」，不是長期的通行證 | 只在登入時驗一次，之後用服務自己發的登入憑證；權限每次現查 |
| Werkzeug `safe_join` 與 FileBrowser 的弱點（連結見上） | 框架內建的路徑檢查、檔案服務的路徑與分享功能最常出事 | 自己寫嚴格的路徑層；所有路由同一個授權關卡；公開連結只能讀；案例都寫成測試 |
| [Flask 文件：Waitress](https://flask.palletsprojects.com/en/stable/deploying/waitress/) | 整個請求先收完才交給程式 | 改用串流的 cheroot，先驗身分、先查空間 |
| [web.dev：安全地提供使用者上傳的內容](https://web.dev/articles/securely-hosting-user-data) | 上傳的檔案跟網站同來源會變成攻擊入口；建議 `nosniff`、強制下載、`Content-Security-Policy: sandbox` | 檔案回應都加；網頁放在不同的來源 |
| rclone 的 `.partial`（連結見上） | 半個檔案不能出現在正式位置；要處理同名檔與殘留的暫存檔 | 暫存區 → 核對 → 原子改名，啟動與維護時清暫存 |
| 微軟文件：[SetWaitableTimer](https://learn.microsoft.com/windows/win32/api/synchapi/nf-synchapi-setwaitabletimer)、[System Wake-up Events](https://learn.microsoft.com/en-ie/Windows/Win32/power/system-wake-up-events) | 計時器可以把電腦從睡眠叫醒；自動醒來的電腦沒人撐住很快又睡 | 用計時器叫醒並立刻撐住 |
| [CPython gh-74157](https://github.com/python/cpython/issues/74157) | Windows 上主執行緒的鎖等待收不到 Ctrl+C | 每秒醒來一次 |
| [SQLite：busy handler](https://www.sqlite.org/c3ref/busy_handler.html) | 可能死結時不等待，直接回 SQLITE_BUSY | 切換 WAL 時自己重試 |

### 檔案結構

```
arthur-drive-host/
├── pyproject.toml              套件設定（相依套件只寫下限）
├── requirements.txt            執行用的套件，版本全部鎖定
├── requirements-dev.txt        開發與測試用（另外裝 pytest 與用戶端模組）
├── requirements-build.txt      打包用（另外裝 PyInstaller）
├── pytest.ini
├── conftest.py                 測試共用的 fixture：假時鐘、假的硬碟剩餘空間、臨時資料夾
├── packaging/
│   ├── arthur-drive-host.spec  PyInstaller 的設定
│   ├── arthur-drive-host.ico   圖示（跟阿舍雲管理同一個）
│   └── smoke_test.py           打包之後的冒煙測試
├── src/arthur_drive_host/
│   ├── cli.py                  指令：serve 與經過管理入口的管理指令
│   ├── service.py              把各部分組成一個服務；三個入口、維護工作、runtime.json
│   ├── server.py               cheroot，只聽 127.0.0.1；CloseAwareGateway
│   ├── api_admin.py            管理入口 /admin/v1
│   ├── api_program.py          私人入口 /api/v1
│   ├── api_web.py              公開入口 /web/v1
│   ├── api_common.py           三個入口共用：錯誤格式、送出檔案
│   ├── access.py               分享、連結（公開／不公開）、人員，以及唯一的授權函式
│   ├── explorer.py             監看雲端資料夾：檔案總管的改動進活動紀錄
│   ├── recycle.py              垃圾桶：檔案總管刪的從資源回收筒複製一份、救回
│   ├── filetypes.py            檔案的類型名稱（檔案總管的「類型」）
│   ├── folder_quota.py         可以編輯的連結的資料夾上限：用量、預留、檢查
│   ├── protect.py              連結隨機碼的加密（Windows DPAPI）
│   ├── auth_google.py          驗證 Google 的 ID token
│   ├── sessions.py             網頁的登入憑證
│   ├── limits.py               公開入口的次數上限、被拒絕的紀錄上限、一次性下載票
│   ├── authz.py                程式與金鑰
│   ├── storage.py              上傳、下載、刪除、改名、移動、垃圾桶、用量
│   ├── core/paths.py           路徑安全層
│   ├── core/rules.py           清醒時段、權限、空間上限與各種門檻（純計算）
│   ├── awake.py                清醒管理
│   ├── winapi.py               用 ctypes 呼叫的 Windows API
│   ├── db.py                   SQLite 與活動紀錄
│   ├── backup.py               資料庫的備份與還原
│   ├── folder_backup.py        雲端資料夾的備份（複製到另一個位置）
│   ├── settings.py             設定的讀寫
│   ├── home.py                 服務自己的資料放哪裡
│   ├── logs.py                 服務紀錄
│   ├── tailscale.py            Tailscale 的檢查（只讀）
│   └── timeutil.py             時間：資料庫與 API 一律 UTC，時段用本地時間
└── tests/
    ├── test_*.py               單元與整合測試
    └── e2e/                    在臨時埠起真的服務、用真的用戶端模組與真的 HTTP 連線；在主控台按 Ctrl+C
```

### 已知限制

- 只在 Windows 10／11 上執行與測試過。清醒管理、喚醒計時器、POSIX 語意的改名、檔案編號都用到 Windows 與 NTFS。
- 服務由阿舍雲管理在你登入 Windows 後啟動：重新開機後還沒登入之前雲端不在線上（Windows 更新後的自動登入能補上這個空窗，`doctor` 會提醒）。喚醒計時器只在服務執行中才存在。
- 關機（包括「快速啟動」的關機）不會被計時器叫醒，只有睡眠可以。
- 清醒時段設成沒有時，維護工作只在服務啟動時跑。
- 服務不把路徑轉成 NFC。用戶端模組與網頁送出前會轉（macOS 的檔名是 NFD）；阿舍雲管理跟檔案總管一樣保留磁碟上原本的名稱；直接呼叫 API 的程式要自己轉，不然同一個名字會有兩種寫法。
- 覆蓋到一半當機（垃圾桶的硬連結建好了、新檔還沒換上去），用量會多算一次舊檔，直到下一次重新計算。
- PUT 在讀內容之前被拒絕時，伺服器送出回應就關連線（cheroot 不會先把剩下的內容讀完再關），用戶端偶爾讀不到拒絕的回應、只看到連線中斷。上傳前的檢查已經擋掉絕大多數情況，這只會發生在兩步之間空間剛好被用完時。
- 公開入口沒登入的請求照訪客的位址各自計算（每個位址每分鐘 120 次），另外還有全域的上限（每分鐘 600 次）。位址取自 `X-Forwarded-For` 最右邊的一個，而且只在請求是從本機（Tailscale 的轉送）來的時候才信；還沒實測 Funnel 實際怎麼帶這個標頭。Funnel 沒帶時，所有訪客會算成同一個位址，跟以前只有全域上限一樣：有人一直送沒登入的請求，還沒登入的人會暫時被擋（已經登入的人、拿著有效連結的請求不受影響）。
- 批次上傳與批次下載合併成一筆紀錄，用的是記憶體裡的對照（保留 24 小時）：服務在批次進行中重新啟動，之後的檔案會另外合併成新的一筆。
- 網頁的打包下載：同一個人一次只能打包一份；做好之後 1 小時內沒下載就刪掉；服務重新啟動，打包中與還沒下載的都會不見，要重新打包。
- 一次性下載票只放在記憶體裡，服務重新啟動後還沒用的票全部失效（本來就只有 60 秒）。
- 直接在檔案總管改名或搬動：兩個檔案互換名稱，檔案的分享會留在原本的名字上（服務在跑時監看會用檔案編號糾正，服務沒在跑時救不回來）；服務沒在跑時同一個檔案先存檔又改名，記下的編號已經舊了，找不到就停用。資料夾沒有這兩個問題。舊版就停用的分享與連結不會自動救回。
- 檔案總管的改動：服務登記自己的寫入之後 10 秒內，同一個位置上別的程式做的改動會被當成服務自己的而不記；一次刪掉的很多個項目只記一筆，要從「垃圾桶」頁一項一項救回；暫存檔換名合併的判斷看的是 2 秒內的事件，存得很慢的軟體可能記成「刪除＋新增」。
- 檔案總管刪的複本是照位置與時間到資源回收筒裡找最接近的那一項；同一個位置在 10 分鐘內刪了好幾次時，複製的可能是別次刪的那一份。
- 經過 Funnel 傳大檔案的實際速度還沒量過。
- `doctor` 解析 Tailscale 狀態的部分，是照 `tailscale status --json` 與 `tailscale serve status --json` 的欄位寫的，還沒有對過各版本的實際輸出。
- 可以編輯的連結：上傳開始之後才停用連結、改成檢視、調低資料夾的上限、關掉公開入口的總開關，進行中的上傳照樣完成；之後的請求才照新的設定。程式的「允許從網際網路連」與空間上限也一樣。
- 資料夾的上限：直接用檔案總管放進那個資料夾的檔案，最晚 60 秒後才算進來。內容跟位置上的檔案完全一樣的重傳，只有帶了檢查碼（`X-Arthur-Sha256`）才不算；網頁不在瀏覽器裡算檢查碼，所以接近上限時，從網頁重傳同一個檔案也會被擋。
- 用量掃描期間經過阿舍雲的寫入，掃完後加回去；掃描已經算到的那幾筆會多算一次，直到下一次掃描。
- 資料庫被清空後在設定頁按了「開始」而不是「還原」，舊的 `latest.db` 會改名成 `kept-<時間>.db` 留著（不會被新的資料庫蓋掉），但設定好之後阿舍雲管理不再提供還原：要還原的話，先停掉服務，把那份備份複製成設定資料夾裡的 `arthur-drive.db`（先刪掉 `-wal`、`-shm`）。
- 從 MSIX 封裝的 App（例如某些桌面 App 內建的終端機）執行管理指令或服務時，Windows 會把 `%LocalAppData%` 虛擬化：寫進設定資料夾的東西只有那個 App 看得到（在 `%LocalAppData%\Packages\<套件>\LocalCache\Local\ArthurDrive`），讀的時候那份副本會蓋過真正的檔案。要管理真正的設定請用一般的終端機或阿舍雲管理，或用 `--home` 指到 `%LocalAppData%` 以外的地方。
- 雲端資料夾的備份：預設關閉，沒打開就只有一顆硬碟上的一份。備份不跟著刪，備份會越來越大，要自己清；改過的檔案直接覆蓋，改壞了救不回前一版。同一個磁碟只看磁碟代號，同一顆實體硬碟的兩個分割區不會提醒。正在被寫入的檔案可能複製到寫了一半的內容（複製完發現檔案又變了會標「有改動」，下一輪再複製一次）。服務停止時正在複製的大檔案，最多等 10 秒，沒複製完的暫存檔留在備份位置裡（名稱 `.arthur-backup-*.tmp`）。

---

# 架設 SOP / Setup Guide

## Part A. 平常怎麼執行：交給阿舍雲管理

裝好阿舍雲管理（安裝檔裡已經包含這個服務的執行檔）之後，就不需要這份 SOP 的其他部分：阿舍雲管理在你登入 Windows 後啟動服務、當掉時重新啟動，第一次執行時請你選雲端資料夾，設定、程式金鑰、分享、連結都在它的畫面裡做。安裝與 Tailscale 的步驟在專案外層 README 的「上線 SOP」。

想在命令列查看或管理時，可以直接用安裝好的執行檔下指令，例如：

```powershell
& "$env:LOCALAPPDATA\Programs\ArthurDrive\host\arthur-drive-host.exe" status
```

指令會找到阿舍雲管理帶起來的那個服務，經過它的管理入口操作（可用的指令見 Part E）。

## Part B. 環境需求（從原始碼執行或開發時）

- Windows 10 或 11（64 位元）。
- Python 3.12。沒有的話：`winget install Python.Python.3.12`，或到 python.org 下載。裝好後 `py -3.12 --version` 要印得出版本。

## Part C. 從原始碼安裝

### 1. 建虛擬環境

虛擬環境是給這個專案專用的一份 Python 與套件，裝在 `.venv` 資料夾裡，不影響電腦上的其他程式。之後的指令都直接用 `.venv\Scripts\` 底下的版本，不需要先「啟用」它。

```powershell
cd arthur-drive-host
py -3.12 -m venv .venv
```

### 2. 安裝套件

只要執行服務：

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pip install -e .
```

要開發或跑測試（另外裝 pytest 與旁邊的 `arthur-drive-client`）：

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt
```

要打包成執行檔（另外裝 PyInstaller）：

```powershell
.venv\Scripts\python -m pip install -r requirements-build.txt
```

`requirements*.txt` 鎖定每個套件的版本；`pyproject.toml` 只寫下限（Werkzeug 3.1.6 以前的 `safe_join` 在 Windows 上有已知的繞過方法）。

## Part D. 不用阿舍雲管理，從命令列執行

阿舍雲管理正在執行時不要這樣做：同一個設定資料夾只能有一個服務，第二個會直接告訴你已經在執行。

### 1. 選雲端資料夾

```powershell
.venv\Scripts\arthur-drive-host setup --data D:\ArthurDrive
```

資料夾不存在會建立（上一層要存在）。私人入口的埠號預設 47421，要換的話加 `--port <埠號>`；公開入口的埠號（預設 47422）用 `settings set public_port <埠號>` 改。

### 2. 啟動服務

```powershell
.venv\Scripts\arthur-drive-host serve
```

- 印出 `ARTHUR_DRIVE_STATE=running` 與兩個入口的埠號，表示已經在聽。
- 按 Ctrl+C 停止，或在另一個終端機執行 `arthur-drive-host stop`。
- 測試，或不想讓服務管睡眠時，加 `--no-power-management`：不撐住、不叫醒電腦，其他照常。

### 3. 建立程式與金鑰（服務要在執行中）

```powershell
.venv\Scripts\arthur-drive-host app add diary --key-file diary.key
```

- 程式名稱用英數字、`-` 與 `_`，最多 40 個字，第一個字要是英數字。它會出現在紀錄裡，也決定預設的根資料夾 `apps\diary`。要讓它碰整個雲端資料夾用 `--root /`，指定別的位置用 `--root 其他/資料夾`。
- 金鑰只會出現這一次。`--key-file` 把它寫進一個新檔案、不印在畫面上（檔案已經存在時不覆蓋）；不給的話印在畫面上。用戶端設定好之後把這個檔刪掉。

### 4. 網頁要用的設定（服務要在執行中）

```powershell
.venv\Scripts\arthur-drive-host settings set owner_email <你的 Google 帳號>
.venv\Scripts\arthur-drive-host settings set google_client_id <用戶端 ID>.apps.googleusercontent.com
.venv\Scripts\arthur-drive-host settings set web_url https://<帳號>.github.io/<repo>/
.venv\Scripts\arthur-drive-host settings set public_enabled on
```

Google 用戶端、GitHub Pages、Funnel 怎麼準備，見專案外層 README 的「上線 SOP」。`settings` 不給動作時列出全部設定與說明。

### 5. 檢查

```powershell
.venv\Scripts\arthur-drive-host doctor
.venv\Scripts\arthur-drive-host status
```

`doctor` 檢查服務有沒有在回應、Tailscale（裝了沒、連上沒、MagicDNS、HTTPS 憑證、金鑰到期）、私人入口（8443 埠有沒有轉到服務、有沒有被誤開成公開）、公開入口（443 埠的 Funnel 有沒有轉到服務，並從這台電腦連一次）、喚醒計時器、網頁登入的設定，以及 Windows 更新後的自動登入；服務沒在執行時只檢查 Tailscale。它只讀狀態，不改任何設定。`status` 顯示雲端資料夾、用量、垃圾桶、清醒時段與現在的判斷、有哪些程式。

## Part E. 管理指令總覽

都是 `arthur-drive-host <指令>`（從原始碼執行時是 `.venv\Scripts\arthur-drive-host`）。除了 `serve`、`setup`、`status`、`doctor`，都要服務在執行中（經過它的管理入口）。全域選項 `--home <資料夾>` 指定服務的設定資料夾。

| 指令 | 做什麼 |
|---|---|
| `serve [--port <埠號>] [--public-port <埠號>] [--admin-port <埠號>] [--no-power-management]` | 啟動服務（埠號給 0 由系統挑一個空的埠；管理入口預設就是 0） |
| `stop` | 停止執行中的服務 |
| `setup --data <資料夾> [--port <埠號>]` | 第一次設定：雲端資料夾與私人入口的埠號 |
| `status` | 目前的狀態 |
| `doctor` | 檢查服務、Tailscale 與兩個入口 |
| `settings [show]` | 列出設定與說明 |
| `settings set <名稱> <值>` | 改一項設定（文字設定給 `-` 清掉）。名稱：`quota_gb`、`min_free_disk_gb`、`others_file_limit_mb`、`trash_retention_days`、`private_port`、`public_port`、`data_root`、`owner_email`、`google_client_id`、`app_client_ids`（逗號分開）、`web_url`、`web_origins`（逗號分開）、`public_enabled`（`on`／`off`） |
| `app add <名稱> [--root <資料夾>] [--key-file <檔案>]` | 建立程式與金鑰 |
| `app list` | 列出程式、金鑰開頭、狀態、能不能從網際網路連、最後上線時間與用戶端版本 |
| `app disable <名稱>`／`app enable <名稱>` | 停用（下一個請求就被拒絕）／重新啟用 |
| `app public-on <名稱>`／`app public-off <名稱>` | 允許／不允許這個程式從網際網路（公開入口）連 |
| `app rotate-key <名稱> [--key-file <檔案>]` | 換新金鑰，舊的立刻失效 |
| `app remove <名稱> --yes` | 刪掉程式的設定與金鑰（它存過的檔案不動：之後新增的程式用同一個資料夾，會讀得到這些檔案；阿舍雲管理新增程式時，資料夾裡已經有東西、或跟別的程式的資料夾重疊，會先問） |
| `quota [<GB>]` | 看或改空間上限（100–1000，預設 500） |
| `usage [--rescan]` | 看用量；`--rescan` 現在把整個雲端資料夾掃一次 |
| `schedule [<時段> …] [--none]` | 看或改清醒時段，例如 `schedule 09:00-24:00`、`schedule 07:00-09:00 18:00-24:00` |
| `awake until <時間>` | 保持清醒到某個時間（例如 `02:00`；已經過了就是明天的這個時間） |
| `awake sleep-now` | 這一段時段不再撐住，電腦可以照平常的設定睡 |
| `awake clear` | 取消手動設定，回到照時段 |
| `trash list` | 列出垃圾桶 |
| `trash restore <編號> [--to <位置>]` | 救回；原本的位置已經有東西時用 `--to` 救到別處 |
| `trash empty --yes` | 永久刪除垃圾桶裡的全部 |
| `share add <位置> <Google 帳號> [--role viewer\|editor]` | 把檔案或資料夾開給某個 Google 帳號（預設檢視） |
| `share list` | 列出分享（含已停用的與原因） |
| `share remove <編號>` | 收回 |
| `link add <位置> [--days <天數>] [--no-expiry] [--signed-in] [--edit [--quota-mb <MB>]]` | 建立連結（預設公開、30 天後到期、只能檢視；`--signed-in` 是不公開，要登入才能看；`--edit` 讓拿到連結又登入的人可以上傳、刪除，只限資料夾、一定是不公開，資料夾上限預設 1024 MB） |
| `link list` | 列出連結（公開或不公開） |
| `link disable <編號>`／`link enable <編號>`／`link remove <編號>` | 停用／重新啟用／刪除連結 |
| `events [--limit <筆數>] [--actor <身分>] [--action <動作>] [--search <文字>]` | 最近的活動紀錄（預設 30 筆）。身分例如 `admin`、`app:diary`、`web:someone@gmail.com` |

改分享的權限、重新套用停用的分享、整個人停用、撤銷登入，在阿舍雲管理裡做。

## Part F. 環境變數總覽

| 變數 | 必填 | 說明 |
|---|---|---|
| `ARTHUR_DRIVE_HOST_HOME` | 否 | 服務的設定資料夾（資料庫、紀錄、runtime.json）。優先順序：`--home` 參數 > 這個變數 > `%LocalAppData%\ArthurDrive`。阿舍雲管理啟動服務時一律用 `--home` 明講 |
| `ARTHUR_DRIVE_ADMIN_TOKEN` | 否 | `serve` 用這個當管理入口的權杖（至少 32 個字），讀了就從環境變數裡拿掉。阿舍雲管理用它交權杖；沒給時服務自己產生 |
| `ARTHUR_DRIVE_TEST_HOST_EXE` | 否 | 只給端對端測試用：設成打包好的執行檔，測試改用它跑服務 |

## Part G. 跑測試

```powershell
.venv\Scripts\python -m pytest
```

- 全部跑一次大約 2 分鐘，大部分是端對端測試（`e2e`）：在臨時埠起真的服務、用真的用戶端模組與真的 HTTP 連線，也包括在隱藏的主控台裡按 Ctrl+C。
- 只跑快的：`.venv\Scripts\python -m pytest -m "not e2e"`。
- 標成 `windows` 的測試用到 Windows 才有的功能（API、junction、8.3 短檔名），在其他系統上自動跳過。
- 測試只用臨時資料夾，不會碰到你真的雲端資料夾與 `%LocalAppData%\ArthurDrive`。

## Part H. 打包成執行檔

平常由阿舍雲管理的 `packaging\build_installer.bat` 一起做（見阿舍雲管理的 README）。單獨打包這個服務：

```powershell
.venv\Scripts\python -m pip install -r requirements-build.txt
.venv\Scripts\python -m PyInstaller packaging\arthur-drive-host.spec --noconfirm
.venv\Scripts\python packaging\smoke_test.py dist\arthur-drive-host\arthur-drive-host.exe
```

第一行先讓 venv 跟鎖定的版本一致（PyInstaller 打包的是 venv 裡裝的版本）。結果在 `dist\arthur-drive-host\`（整個資料夾一起帶走）。冒煙測試印出「通過」才算打包成功。要拿打包好的執行檔跑完整的端對端測試：

```powershell
$env:ARTHUR_DRIVE_TEST_HOST_EXE = (Resolve-Path dist\arthur-drive-host\arthur-drive-host.exe).Path
.venv\Scripts\python -m pytest -m e2e
Remove-Item Env:ARTHUR_DRIVE_TEST_HOST_EXE
```

防毒的即時掃描偶爾會在 PyInstaller 還在寫執行檔時抓住它（`PermissionError` 之類），重新執行一次就好；`build_installer.bat` 會自己重試三次。

---

# English

## arthur-drive-host — The arthur-drive Service

The service that runs on the host (the Windows PC that holds the cloud folder): it manages the files in the cloud folder, the program keys, the trash, the storage quota, the awake schedule and wake-ups, and the web app's Google sign-in, shares and links. It has three entrances: the admin entrance used by the manager, the private entrance your programs reach through `tailscale serve`, and the public entrance the web app reaches through Tailscale Funnel. This document has two independent parts; read whichever you need:

- **[Project Report](#project-report)**: why it is designed this way, what went wrong, how it was fixed
- **[Setup Guide](#setup-guide)**: how it normally runs, how to install and start it from source, what management commands exist, how to run the tests and build it

The two parts are deliberately separate; don't read them interleaved. The report is background knowledge; the guide is an operating manual.

---

## Project Report

### What This Is

A Python 3.12 + Flask + cheroot + SQLite service that listens on 127.0.0.1 only. Normally it is packaged as an executable and installed together with the Windows app 阿舍雲管理 (the manager), which starts and supervises it after you sign in to Windows; all settings are changed in the manager. It can also run and be managed from the command line without the manager (`arthur-drive-host …`).

"The folder is the cloud": the service reads the disk directly every time, with no separate index and no import or sync step. Whatever you add, rename, move or delete with File Explorer is immediately what arthur-drive shows.

### System Architecture

Where this folder sits in the project:

```
arthur-drive/                      (outer project folder, not deployed itself)
├── arthur-drive-host/             (this folder)
│   ├── src/arthur_drive_host/
│   ├── packaging/                 (building the executable)
│   └── tests/
├── arthur-drive-manager/          (the manager: starts and supervises this service, manages it through the admin entrance)
├── arthur-drive-web/              (the web app: reads and writes through the public entrance)
├── arthur-drive-client/           (the module for programs: reads and writes through the private entrance; used by the end-to-end tests here)
└── data/                          (an example cloud folder, not under version control; the location is your choice)
```

The three entrances:

```
manager, management commands ─▶ 127.0.0.1:<port picked by the system>   admin entrance /admin/v1: a token generated at every start
a program on another device
  ─ https://<host name>.<tailnet>.ts.net:8443 (tailscale serve; only devices in the same tailnet can reach it)
  ─▶ 127.0.0.1:47421                                private entrance /api/v1: program keys
the web app in a browser
  ─ https://<host name>.<tailnet>.ts.net (Tailscale Funnel, 443; anyone on the internet can reach it)
  ─▶ 127.0.0.1:47422                                public entrance /web/v1: Google sign-in, or a link
                         │
                         ▼
          permissions → path safety layer → storage → cloud folder
```

Three more things run inside the service all the time: awake management (holding the PC awake during the windows, waking it when a window starts), watching the cloud folder (changes made in File Explorer go into the activity log), and maintenance (at service start and at the start of every window: clearing temporary files, purging expired trash when a retention is set, log entries and sessions, recounting usage).

Data lives in two places:

```
%LocalAppData%\ArthurDrive\         (the service's own data, not inside the cloud folder)
├── arthur-drive.db                (SQLite: settings, program key hashes, shares, links, people, session token hashes,
│                                    trash, checksum cache, activity log)
├── runtime.json                   (only while running: the admin entrance's port and token, each entrance's port, the state)
└── logs\host.log                  (renamed to host.log.old when it reaches 20 MB)

<cloud folder>\
├── apps\<program name>\           (what each program may read and write by default)
├── …any files you put there…
└── .arthur-drive\                 (hidden; for the service itself, out of reach of all three entrances)
    ├── tmp\                       (temporary files of uploads in progress)
    └── trash\<id>\<original name>  (the trash, never purged automatically by default)
```

`host.log` records the service starting and stopping and the state and errors of the background work, not ordinary requests. Only a request that takes more than 3 seconds to answer gets a "slow request" line with the method, the route pattern (never the actual path or download ticket), the seconds taken and the status code; uploads are left out. If a client reports no answer but there is no slow-request line here, the delay is outside the service (bandwidth, Funnel, Tailscale).

### Why write a service instead of using an existing file server

The first plan was to use copyparty as it is. It was dropped for two reasons: its accounts are password-based, so it cannot grant access to individual files or folders per Google account; and the public entrance requires that a request failing authorization is rejected before any uploaded content is read, with every route going through one authorization function. Both need control over the order in which a request is handled, so the service is written from scratch.

### Three entrances, each its own application

- Each entrance has its own cheroot server and its own port, all on 127.0.0.1 only. The public entrance contains no admin routes at all, rather than having them and blocking them: one misdeclared route can't add an admin feature to the internet. The public entrance holds two Flask applications that each check identity on their own: paths starting with `/api/` go to the program API (keys only; see "Programs can use the public entrance too"), everything else to the web API (Google session tokens and links).
- The admin entrance's port is picked by the system at every start. The private entrance defaults to 47421 and the public one to 47422, both changeable in the settings. The defaults are deliberately outside Windows' dynamic port range (49152–65535): the system may hand ports in that range to other connections at any time (the service's own admin entrance included), and Hyper-V/WSL reserve whole blocks of it, so binding sometimes fails after a reboot.
- Start-up order and handover: the admin entrance opens first, then these lines are printed in order (each flushed at once); the manager reads its state from them, so both sides must change the format together:

  ```
  ARTHUR_DRIVE_ADMIN_PORT=<port>
  ARTHUR_DRIVE_STATE=running | setup_required | problem
  ARTHUR_DRIVE_PRIVATE_PORT=<port>     (only once both entrances are open)
  ARTHUR_DRIVE_PUBLIC_PORT=<port>
  ```

  While no cloud folder is set up (or the configured folder has gone), only the admin entrance opens and the state is `setup_required`; once the manager (or the `setup` command) picks a folder, the service opens the other two entrances and prints the state lines again.
- Stop handlers are installed before the ports are printed: whoever sees the ports may want it stopped right away, and with the default handling still in place the process would be killed without cleaning up.
- Only one service may run per settings folder (a named mutex). A second one exits with exit code 3, which the manager uses to tell "one is already running" apart from a failed start that it should keep retrying.

### Admin entrance: blocking browsers the way Syncthing does

The admin entrance listens on 127.0.0.1 only, but a browser on this PC can reach 127.0.0.1 too: a malicious web page could use your browser to call local services. Syncthing's local admin interface guards against this with an API key and a Host header check ([REST docs](https://docs.syncthing.net/dev/rest.html), [FAQ](https://docs.syncthing.net/users/faq.html)); the same is done here:

- Every request must carry the token. The token is generated at every start: the manager hands it to the service in the `ARTHUR_DRIVE_ADMIN_TOKEN` environment variable (the service removes it from its own environment after reading it, so child processes don't inherit it), and without one the service generates its own. The token and the ports are written to `runtime.json`, in a folder only you on this PC can read. Comparison is constant-time (`hmac.compare_digest`).
- The Host header must be `127.0.0.1` or `localhost` with this port, which blocks DNS rebinding.
- Requests carrying an `Origin` or `Sec-Fetch-Site` header are always refused: requests from the manager and the commands have neither, so having one means a web page in a browser is calling.
- Rejected requests are recorded in the activity log, at most 10 per minute; the rest are only counted.

The management commands use this entrance too, with the same API as the manager: a command finds the port and token in `runtime.json` and asks once more to confirm the service is still there. When the service is not running there are only three exceptions: `setup` records the cloud folder directly (first-time setup), `status` reads the database directly (read-only), and `doctor` only checks Tailscale. In Phase 1 the commands wrote the database directly and notified the service through a named event after changing settings; with the manager added, the same settings would have two write paths and two sets of checks that would drift apart sooner or later, so now only the service writes.

When settings change, everything is checked before anything is written; if one value is wrong, nothing changes. The cloud folder and the two entrances' ports take effect only after the service restarts, which the response points out.

Bug hit: after the awake schedule or "keep awake until" changed, the endpoint used to wake the awake-management thread and answer right away, so "holding awake right now" in the reply was a judgement made before the thread had seen the new settings. Now every request gets a number, and the reply waits until a judgement that had already seen this request when it started has finished (at most 2 seconds). `test_refresh_waits_for_a_judgement_that_saw_the_new_settings` records this.

### Private entrance: listen on 127.0.0.1, publish with tailscale serve

- `tailscale serve` terminates HTTPS on port 8443 (with a certificate Tailscale obtains for `<name>.<tailnet>.ts.net`) and forwards to 127.0.0.1:47421; only devices signed in to the same Tailscale account (tailnet) can reach it, and no Windows Firewall port has to be opened. [shettyhari/Personal-cloud-storage](https://github.com/shettyhari/Personal-cloud-storage) uses the same topology: a Windows PC, a Python service, `tailscale serve`.
- 8443 rather than 443: Funnel, which publishes to the internet, can only use ports 443, 8443 and 10000 ([Tailscale Funnel docs](https://tailscale.com/kb/1223/funnel)), and 443 is reserved for the public entrance. `doctor` checks that 8443 has not been opened to Funnel by mistake.
- Once HTTPS is enabled, the machine name appears in public Certificate Transparency logs; that is how researchers listed thousands of live Funnel nodes ([tprynn](https://tprynn.github.io/2023/07/10/tailscale-funnel-scanning.html), [Attack Research](https://www.attackresearch.com/post/private-until-it-isn-t-frictionless-exposure-via-tailscale-funnels)). So rename the machine to something without personal information first.
- Every request must carry `Authorization: Bearer <key>`. Each program has one key and one root folder it may read and write (default `apps/<name>`). The key appears only when created; the database stores only its SHA-256 and its first 7 characters (so you can tell keys apart). After a key is disabled or replaced, the very next request is rejected: every request checks the database, with no cache.
- Forwarded identity headers are not trusted: any program on this PC can reach 127.0.0.1 and fill in headers such as `Tailscale-User-Login` itself, so they are only kept for reference in rejection records (with a length cap).

The program API (on both the private and the public entrance, with the same paths):

| Method and path | What it does |
|---|---|
| `GET /api/v1/hello` | Program name, root folder, the host's time, the awake windows for the next 14 days, storage usage, protocol version |
| `GET /api/v1/entries/<path>` | List a folder, or describe a file (add `?sha256=1` to also compute its checksum) |
| `DELETE /api/v1/entries/<path>` | Delete a file or folder (into the trash) |
| `POST /api/v1/uploads` | Pre-upload check (`path`, `size`, `sha256`) |
| `PUT /api/v1/content/<path>` | Upload (requires `Content-Length` and `X-Arthur-Sha256`) |
| `GET /api/v1/content/<path>` | Download (supports Range and conditional requests) |

Paths are relative to the program's root folder. Errors are always JSON `{"error": code, "message": text}`, for example `unauthorized` (401), `bad_path` (400), `forbidden` (403), `not_found` (404), `conflict` (409), `checksum_mismatch` (422), `busy` (503, with `Retry-After`), and `quota_exceeded` and `disk_full` (507); requests through the public entrance can also get `public_disabled` (503) and `public_not_allowed` (403).

### Programs can use the public entrance too: no Tailscale on the device

- Why: with only the private entrance, every device running a program must install Tailscale and sign in to your account, which is hard for phone apps, other people's computers and programs on cloud platforms. The public entrance is already on the internet through Funnel; programs use the same address with a key, so any device and language that can make HTTPS requests can use it.
- This is a deliberate loosening: the original design had no key routes on the public entrance at all. Now each program decides: only after "允許從網際網路連" (allow from the internet) is turned on in the manager's Programs page (or with `app public-on <name>`), off by default, and never while the public entrance's master switch is off. The private entrance is unaffected by either switch.
- Protections:
  - Keys are 256-bit random values stored only as hashes, so they can't be guessed; as on the private entrance, a program reaches only its own root folder, and the next request after disabling or replacing a key is rejected.
  - Requests without a valid key share the web side's limit of 120 per minute in total (429 beyond that), with at most 30 per minute written to the activity log; all are refused before any upload content is read.
  - Requests carrying an `Origin` header are always refused: programs don't send one, web pages in browsers do. A leaked key therefore can't be used from someone else's web page.
  - Forwarded identity headers are never used, and rejection records don't store them.
  - If a key leaks (for example from a published app that gets unpacked), it reaches only that program's folder; replace the key and the old one stops working at once.
- Costs: what a request through Funnel gets while this PC sleeps (a timeout, a refused connection, or an error page from Tailscale) has not been measured yet; the client treats any response that isn't from arthur-drive as "unreachable" and keeps the file queued. Programs calling HTTP directly have to handle retries themselves. Speed depends on Funnel; how fast a file of about 100 MB goes has not been measured either.
- The `hello` response now includes `entrance` (`public` or `private`), so you can tell which entrance a request used.

Programs that don't use Python can just call HTTP (curl below; `<url>` is `https://<this machine's name>.<tailnet>.ts.net`, plus `:8443` for the private entrance):

```powershell
# Check the connection and the key
curl.exe -H "Authorization: Bearer <key>" <url>/api/v1/hello
# Upload: compute the SHA-256 first (PowerShell: (Get-FileHash report.pdf).Hash.ToLower())
curl.exe -X PUT -H "Authorization: Bearer <key>" -H "X-Arthur-Sha256: <checksum>" --data-binary "@report.pdf" <url>/api/v1/content/2026/report.pdf
# Download, list, delete
curl.exe -H "Authorization: Bearer <key>" -o report.pdf <url>/api/v1/content/2026/report.pdf
curl.exe -H "Authorization: Bearer <key>" <url>/api/v1/entries/2026
curl.exe -X DELETE -H "Authorization: Bearer <key>" <url>/api/v1/entries/2026/report.pdf
```

- An upload needs `Content-Length` (curl adds it) and the content's SHA-256; a mismatch gets 422, and no half-written file ever appears in its final place. For large files, ask once with `POST /api/v1/uploads` first, so a refused upload sends no content.
- Uploading to the same place again overwrites it, and the old file goes to the trash; no need to delete first.

### Public entrance: assume everyone knows the address

Funnel host names land in Certificate Transparency logs, so the public entrance's address is assumed to be known to everyone:

- Without signing in, only the ping, sign-in, sign-in status, and requests carrying a link (an unlisted one also needs a sign-in) or a one-time download ticket get anywhere. Every other request without a valid session token gets 401, and nothing can be listed.
- The public entrance has a master switch, off by default: while it is off, every request (programs' requests included) gets 503 `public_disabled`. Turn it on in the manager's settings.
- Requests without a valid session token or link are limited to 120 per minute in total (a token bucket that can be spent at once, to absorb the small burst when the web app first opens), with 429 beyond that; sign-ins (each verified with Google) are limited to 20 per minute in total; a sign-in request body is at most 16 KB. Requests carrying a valid link are limited to 600 per minute for each link: links get passed around, and whoever has one must not be able to keep the service reading the disk and writing the database just by sending requests (a web upload of a hundred files is about two or three hundred requests, which fits at once).
- The limits are global only, not per address: whether Funnel passes on the visitor's address is not confirmed yet, and `X-Forwarded-For` is not trusted.
- Rejected requests are recorded in the activity log at most 30 per minute; the rest are counted and folded into the next record. The private entrance records every rejection because Tailscale stands in front of it; without a cap here, anyone could keep this PC writing to disk just by sending requests.
- Bug hit: at first, CORS preflight requests (OPTIONS) counted toward the anonymous limit. A web upload of a few hundred files, one preflight per URL, used up the budget and every action of signed-in users stalled; anyone sending junk requests could do the same. Preflights and requests carrying a valid download ticket touch no database, so they no longer count.
- Only the configured web origins are accepted (CORS): the origin of the web app's address, plus any additional origins (for example `http://localhost:8000` for local testing). No cookies, so other sites cannot borrow the browser to send requests on your behalf; no forwarded identity headers are trusted.
- Uploads take two steps, as on the private entrance: `POST …/uploads` answers permission, size, space and location before any content is sent, and reports `exists` for a name clash so the web app can ask whether to overwrite; then `PUT …/content/<path>` sends the content, with `X-Arthur-Overwrite: 1` to overwrite. When a browser upload is refused halfway, the browser often only shows "connection lost"; asking first means a refused upload never starts. People you share with have a 1 GB per-file limit (you have none), and cannot create parent folders as a side effect.
- People you share with and link holders cannot upload shortcuts and programs (415 `blocked_type`): File Explorer reads files such as `.url`, `.lnk`, `.library-ms` and `.searchConnector-ms` by itself as soon as the folder is opened, and their icon can point at someone else's computer, sending this PC's sign-in hash without a click; files such as `.exe`, `.bat`, `.ps1` and `.hta` run when opened, and files in the cloud folder carry no "downloaded from the internet" mark to stop them. The list is `rules.BLOCKED_FOR_OTHERS_EXTENSIONS`, and only the last extension counts; you and programs are not restricted.
- File responses always carry `nosniff` and `Content-Security-Policy: sandbox`. Downloads are forced to save; only images, plain text, audio/video and PDF may be previewed in the web app, the type coming from the service's own table by file extension rather than the uploader's claim, with size limits (images 50 MB, text 2 MB, PDF and audio 100 MB, video 200 MB).
- Downloads use one-time tickets: the web app first exchanges its session token for a ticket valid for 60 seconds, usable once and bound to one file, then downloads with the ticket, so the session token never appears in a URL. Permissions are checked again when the ticket is used (they may have been revoked since it was issued), and a signed-in person's ticket is also bound to the session token it was issued for: signing out, "sign out all devices" or expiry after issuing invalidates the ticket too. Tickets live only in memory.

### Web sign-in: Google's credential is verified once

- Google's ID token expires in about an hour; using it as the pass for every request would sign users out mid-work. So it is verified only once, at `POST /web/v1/auth/login` (google-auth checks the signature, the issuer, that the audience is your Google client ID, the expiry, and that the email is verified), and a session token issued by the service is used after that ([Google: verify the ID token](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token)).
- The session token is an opaque random string, and the database stores only its SHA-256; it expires after 90 days unused, and every use restarts the clock; however often it is used, it always expires 180 days after it was issued (a stolen token cannot stay valid forever by being used now and then; on a 401 the web app asks the person to sign in again and resends the original request). Its "last used" time is written at most once an hour; expired tokens are purged in maintenance. Signing out deletes it; the manager can revoke all of a person's sign-ins or a single device.
- The Arthur Drive app uses the same sign-in. The Android version uses the web client ID as its server client, so its tokens' audience is the web client ID; the Windows/Mac version uses a separate "Desktop app" client, so the audience is that client's ID. The service therefore accepts the web client ID plus any ID in the `app_client_ids` setting (the manager's Settings page, "Google client IDs for apps", up to 10); `ping` still returns only the web client ID.
- An account that is neither the owner nor has any share gets 403 `no_access` at sign-in and no token; so does a person who has been disabled entirely.
- Identity and permissions go by email address, but the Google account's ID (`sub`) is also recorded at the first sign-in and must match afterwards: the same address can change hands (a Google account deleted and recreated by someone else, a company domain changing owners), and the new holder must not inherit shares or the owner's identity. When it really is the same person with a new account, the owner presses 「重設 Google 帳號」 (reset Google account) on the manager's People page.
- Changing the owner's email address revokes the sign-ins of both the new and the old address: devices signed in with the new address would suddenly become the owner and those of the old one would drop to an ordinary person, so both sign in again.
- Permissions don't ride on the session token: every request checks shares and whether the person is disabled, so a revocation takes effect on the next request.
- Fetching Google's public certificates does not use the requests transport that comes with google-auth but the standard library's urllib: requests uses its own certificate bundle (certifi) and doesn't read the Windows certificate store, while the certificates antivirus software swaps in when it inspects HTTPS live only in the Windows store, so verification with certifi fails. Python's `ssl` reads the system store on Windows. The public certificates are cached per the response's Cache-Control (at most 6 hours), with the lock covering only the cache read and write, not the network request.

### Shares and links

- The owner (the Google account in the settings) sees and can change everything, and only the owner manages shares and links and restores from the trash. In the web app and the App, the owner's starting point is called 「阿舍雲端硬碟」.
- People you share with can only address things as "one share + a path below it", so they cannot even write a path outside the share and cannot see the names of the folders above it. Permissions are inherited downward; when several of a person's shares cover the same place, the highest wins. Viewer = list, preview, download; editor = every file operation inside the share: upload (uploading a folder creates its subfolders), overwrite, create folders, rename, move and delete (into the trash). The start of the share itself cannot be deleted, renamed or moved away (403 `share_root`), and moves stay inside the same share; no resharing. A rename by someone it is shared with also cannot turn a file into a type only the owner may place (shortcuts, programs and so on).
- Three levels, set on a file or folder like shares, with a folder covering everything inside:
  - **Public**: anyone with the link can view, no sign-in, and it is always view and download only (editable public links were turned into view-only links when upgrading to 0.3.0; `links.downgraded_at` records when, and the activity log gets a `link_downgraded` entry).
  - **Unlisted**: you need the link *and* a sign-in with any Google account. Signing in without the link shows nothing: a sign-in that comes through an unlisted link (`POST /web/v1/auth/login` with `link`) succeeds even if the account has nothing shared with it, but the session it gets can only see that link. Requests carry both the link (`X-Arthur-Link`) and the session token; without a sign-in the answer is 401 `login_required`. Every open records who it was (`link_open`, with the actor `link:<id>:<email>`), and the first sign-in gets its own `first_login` entry; `GET /admin/v1/links/<id>/visitors` on the admin entrance lists who has opened it.
  - **Private**: only the people it is shared with (the shares above). A person with a share who comes through a link gets the higher of the two roles, and then the link's folder limit does not apply to them.
  - Authorization still goes through `Access.authorize` only; a disabled account is blocked through links too.
- An unlisted folder link can be set to "edit" (like an editor it is shared with: upload, overwrite, create folders, rename, move and delete; the start of the link itself cannot be deleted, renamed or moved away), and then it must have a folder limit (10 MB to 1000 GB): the folder's current total size plus the items that were in it and are now in the trash all count, otherwise whoever has the link could keep uploading and deleting until the trash fills all of arthur-drive's space; emptying the trash frees it. The limit is checked before an upload and when it starts, counting uploads in progress, so several at once cannot jointly exceed it. Every editable link covering the location is checked: with two links to the same folder, or a link with a larger limit inside the folder, every link's limit holds, so switching links does not get around it. Measuring a folder means walking all of it, so the result is remembered per folder for 60 seconds, uploads through arthur-drive are added at once, and it is measured again after moves, restores and trash removal; the walk is not done under any lock the whole service shares. Once the folder is renamed or moved in File Explorer, trash from its old location no longer counts. The address carries a 256-bit random code (after the `#` in the web app's address, so it is never sent to GitHub) and expires after 30 days by default. The database stores only the code's SHA-256 (for lookups) and the code encrypted with Windows DPAPI (so the manager can show the address; only this Windows user on this PC can decrypt it): if the database or a backup is copied away, its links cannot be used directly. When a backup is restored on another PC or by another user, the links still work, but the manager cannot show their addresses; create a new link to pass one on again; the "last opened" time is written at most once a minute.
- Every route of the web entrance goes through the same authorization function (`Access.authorize`).
- Shares and links record "the path + the identity of the item at the time". When the item at the path disappears or is replaced by another, the share is disabled automatically and flagged in the manager, rather than silently applying to a same-named folder created later:
  - Folders: the NTFS file ID must match exactly (renaming and moving keep it; deleting and recreating a same-named folder changes it).
  - Single files: it counts as long as that location is still a file. Measured on NTFS: temporary file + `os.replace` (which arthur-drive's own overwrite uses), temporary file + `ReplaceFileW` (Office and the like), and deleting the old file then renaming all change the file ID; with exact matching, every save by the other person would break the share.
- Renames and moves done through arthur-drive (the manager, the web app) carry shares and links along. So do renames and moves done directly in File Explorer (database version 9, `identity.py`): shares, links and item codes record the NTFS file ID, and when the original item is no longer at its path, `OpenFileById` finds where it is now; if it is still in the cloud folder, not under `.arthur-drive\`, and the same kind, the path is updated, together with every share, link and code under it by prefix, in one transaction, and the activity log records `share_followed`/`link_followed`. While the service runs, a rename seen by the watcher is handled at once; for changes made while it was not running, shares and links are all checked at startup and item codes when they are used. Only when the item cannot be found (deleted, sent to the Recycle Bin, moved out of the cloud folder) is it disabled, and anything already disabled is never revived automatically. "Still the same item": a folder must be at the path with the same file ID (a new folder created with the old name makes it look for the old one); for a file it is enough that the path is still a file, and the recorded ID is refreshed, because saving in Word, Excel, Notepad and the like produces a new file ID (measured). A "rename" from the watcher is followed only when the old path is gone and the new one exists (so a save's "write a temp file, then rename" does not drag the share onto the temp file); a cross-folder "move" the watcher guessed is followed only when the ID at the new location matches. Off Windows/NTFS (for example when the tests run on a Mac), an item that cannot be found is disabled as before.

- An address names an item, not who it is for (as in Google Drive): `<web app address>#item=<code>`. The code is a 16-byte random value (22 characters), one per item and the same whoever copies it, kept in the `items` table (code, path, kind, file ID). It is not a secret: opening it still needs sign-in and is judged by each person's own access. `GET /web/v1/items/<code>` turns it into `{space, path, kind, role}` for the signed-in person: the owner gets `drive` and the full path; someone it is shared with gets the topmost of the shares covering it as the space (so the path starts at the highest level they can see and no names outside it show), with the highest role as before. Missing, gone, in the trash (even for the owner) and no access all give the same 404 `item_not_found` and the same sentence; requests through a link cannot use it. Folder listings carry the current location's `item` (for signed-in people only), and the web app always shows it in the address bar, so the address can be copied at any time; a file's code comes from `POST /web/v1/spaces/<space>/item/<path>` (the web app's "Copy address"). The share address the manager copies is also the item's `#item=` (`share_dict`'s `url`; a disabled share falls back to the old format), and the Files page's "Copy address" uses `POST /admin/v1/items`.
- Old share addresses `<web app address>#space=s<share id>` still work: members of that share open it directly; anyone else (the owner, or someone with a parent folder) has the web app ask `GET /web/v1/shares/<id>/location`, which uses the share's current location and that person's own access to find where to open it, or gives the same "not found". After opening, the address bar switches to `#item=`. If they are not signed in yet the address is kept and opened after sign-in.
- The checks page's "機器名稱" (machine name) is ✓ when the first part of the name contains neither this PC's name nor the Windows user name (still with the note that it is recorded publicly in certificate transparency logs), and ! only when it does. When the checks page connects to the public entrance once, and when fetching Google's public certificates, HTTPS on Windows trusts only the ROOT store of the Windows certificate store (`tls.py`; the client module's README explains why).

- Shares of the same item with the same role are one share (`shares.group_id`, database version 7): it can have several people, who use one address; view and edit are two shares (the address is now the item's `#item=`, the same for both; the old `#space=s<group id>` still works). Each person is still a row: revoking one person or disabling one account affects only them, and removing the last person removes the share. A person has only one role per item; changing it moves them to the other role's share. Group ids come from a counter and are never reused (an old address never opens a new share). The upgrade merges rows with the same item, role and item identity. `GET /admin/v1/shares` on the admin entrance has `groups` (one entry per share, members sorted by name, `members_text`). Several people are added at once with `POST /admin/v1/shares/batch`: `emails` is a list of addresses separated by half-width commas (surrounding spaces and line breaks are accepted); with `dry_run` it only reports what would happen (`added`, `moved` (already in the other role, will change), `invalid`, `duplicates`, `already`), and the real call checks everything and then writes in one transaction, with one activity-log entry per person and nothing written if anything fails partway.
- People's names: the owner can give each person a name (`PATCH /admin/v1/people/<email>`, `people.display_name`). The order is the owner's name > the name Google gave at sign-in > the email; the admin entrance attaches it to shares, people, a link's visitors, the activity log (`actor_name`) and the file listing's `share_names`.

### Path safety layer: resolve first, then check, no framework safe_join

Every path from every entrance goes through `core/paths.py` before it can touch the disk:

- First each segment is checked against Windows naming rules: rejected are `..`, absolute paths, drive letters, UNC, device names (`CON`, `NUL` and so on, including forms with an extension such as `CON.txt`), `:` (alternate data streams), trailing dots and spaces, and repeated slashes (`a//b`).
- Then the path is walked segment by segment from the root of the cloud folder, confirming no segment is a link (a symlink, junction or other reparse point) or the service's own `.arthur-drive`. 8.3 short names and case differences are settled by what the walk actually reaches.
- The rules are stricter than Windows itself: better to reject a few legal but odd names than to allow two spellings of one location. Names created with File Explorer that the API cannot address (for example ending in a dot) are left out of folder listings.

Werkzeug's `safe_join` is not used: one Windows bypass after another has been found in it — [UNC paths](https://advisories.gitlab.com/pypi/werkzeug/CVE-2024-49766/), [device names](https://advisories.gitlab.com/pypi/werkzeug/CVE-2025-66221/), [device names with extensions](https://advisories.gitlab.com/pypi/werkzeug/CVE-2026-21860/), [multi-segment paths](https://advisories.gitlab.com/pypi/werkzeug/CVE-2026-27199/) — which is also why Werkzeug is pinned to 3.1.6 or later. The FileBrowser file service had 2026 vulnerabilities of the kinds [check before normalizing](https://www.rapid7.com/db/vulnerabilities/cve-2026-48777/), [repeated slashes bypassing rules](https://feedly.com/cve/CVE-2026-25890), [a public-share API that deletes files without signing in](https://osv.dev/vulnerability/CVE-2026-44542) and [following links out of scope](https://advisories.gitlab.com/golang/github.com/filebrowser/filebrowser/v2/CVE-2026-54094/). All these cases are tests. Flask by default merges repeated slashes and redirects; that is turned off here (`merge_slashes = False`) so `a//b` is simply rejected.

### Saving: temporary file → verify → atomic rename; on overwrite the old file goes to the trash first

- Uploaded content streams into `.arthur-drive\tmp`, and only after its size and SHA-256 (sent by the client in the `X-Arthur-Sha256` header; the web app doesn't send one and the service computes it) check out is it atomically renamed into place. The final location only ever holds complete files; if the connection drops mid-upload the temporary file is deleted at once, and if the service is killed it is cleared at the next start. rclone users have reported [`.partial` files showing up in the final location](https://forum.rclone.org/t/copy-files-to-sftp-without-partial-files/45107) and [renames colliding with an existing file](https://forum.rclone.org/t/error-renaming-partial-file-if-its-file-already-exists-on-remote/52667/4); here the host does the temporary file and the rename itself.
- On overwrite, a hard link to the old file is first created in the trash, then the new file is swapped in atomically, so there is no moment when the file is missing. When a hard link cannot be created, the old file is moved instead.
- Bug hit: `os.replace` (MoveFileExW) returns "access denied" when the destination is open for reading, even if the reader allows deletion; in other words, a file could not be overwritten while someone was downloading it. On that error the rename is now retried with POSIX semantics (`FileRenameInfoEx`, Windows 10 1809+, NTFS): the name switches to the new file immediately and the open download keeps reading the old content. Rust's standard library `fs::rename` retries the same way on Windows for the same error.
- Downloads open files allowing others to rename and delete them at the same time (`FILE_SHARE_DELETE`). Python's built-in `open()` doesn't, so a file being downloaded would block overwrites and deletes.
- Identical content is not uploaded again: when the pre-upload check finds the same size and SHA-256, it answers "skip". A computed checksum is stored in the database and reused as long as the file's size and modification time are unchanged.
- Writes to the same location happen one at a time, but the lock is held only during the short "commit" (moving files, renaming, writing the database), not while the content is being received; otherwise one slow connection would block every operation on that location. The trash's "restore" and "expiry purge" also lock each other out by trash item ID.

### Uploads take two steps; rejected requests are not read

- First `POST /api/v1/uploads` with the path, size and SHA-256; the service checks for location conflicts, the quota and free disk space, and answers "upload" or "skip". The request is tiny, so a rejection wastes nothing.
- Then `PUT /api/v1/content/<path>` with the content. The PUT checks again before reading any content, and a rejection is answered with `Connection: close` so the body is not received in full. Chunked uploads are refused (411): without the size there is no checking space in advance.
- cheroot rather than Waitress: Waitress receives the whole request before handing it to the application ([Flask docs](https://flask.palletsprojects.com/en/stable/deploying/waitress/): "full request data is always buffered"), so a rejected large upload would still be received in full. cheroot streams the body to the application, which can check the key and the space before reading.
- Bug hit: before sending a response, cheroot reads and discards any unread request body (so the next request on the same connection doesn't read leftovers), skipping that only when it decides itself to close the connection (for example on 413); a `Connection: close` added by the application does not make it skip, so a rejected large upload was still received in full. `CloseAwareGateway` in `server.py` tells cheroot the connection is closing whenever the application answers with `Connection: close`. `test_plain_cheroot_waits_for_the_body` records cheroot's original behavior: when that test starts failing, cheroot honors `Connection: close` by itself and this layer can go.

### Resumable uploads (for the app)

Large uploads from the app often lose the connection, so the web entrance also offers resumable uploads following [tus 1.0](https://tus.io/protocols/resumable-upload) core plus creation (only that subset, with arthur-drive's own fields when opening an upload):

| Request | Purpose |
| --- | --- |
| `POST /web/v1/spaces/<space>/resumable` | Open an upload: `path`, `size`, `sha256` (required), `overwrite`. The same checks as a normal upload (permission, type, size limit, folder limit, space); if they pass, the size is reserved. The response carries the ID and `Upload-Offset: 0`. |
| `HEAD`/`GET /web/v1/resumable/<id>` | Ask how much has arrived (`Upload-Offset`, `Upload-Length`). |
| `PATCH /web/v1/resumable/<id>` | Continue from `Upload-Offset` with `Content-Type: application/offset+octet-stream`; `Content-Length` is required. A wrong offset gets 409 `offset_mismatch`. When the last byte arrives, the SHA-256 is verified and the file is saved in place (the same temporary file → verify → rename), and the response carries `done` and the result. |
| `DELETE /web/v1/resumable/<id>` | Give up: delete what arrived and release the reservation. It succeeds right away even while a piece is being received: the upload is marked cancelled and is deleted, and its reservation released, when that piece ends. |

- Partly received content lives in `.arthur-drive\uploads` (`<id>.part` plus `<id>.json`) and survives dropped connections and service restarts. Uploads with nothing sent for 7 days are deleted by maintenance and their reservation released; uploads that never received a single byte are deleted after 24 hours (expired ones are also cleared whenever a new upload is opened). At most 50 at a time per person (beyond that, 429 `too_many_uploads`); for anyone but the owner, the declared sizes of unfinished uploads add up to at most twice the "others' single-file limit" (beyond that, 429 `pending_too_large`): opening an upload reserves its whole size, so without this, opening uploads and never sending could hold the space. Before the last piece is saved, the session, a disabled account and the permission are checked again, as for a normal upload; if that fails what arrived is kept, and an empty piece after signing in again saves it.
- Only the identity that opened the upload (the same account, and for links the same link) can continue or cancel it, and every `PATCH` checks permission again: if a share is revoked or a link disabled mid-upload, it cannot continue.
- The reservation counts toward the quota, so an upload does not find out at the very end that it does not fit.

### Thumbnails and zip downloads (for the web and the app)

| Request | Purpose |
| --- | --- |
| `GET /web/v1/spaces/<space>/thumbnail/<path>` | An image's thumbnail: WebP, 320px on the long side. The `ETag` follows the original's size and modification time, and a matching `If-None-Match` gets 304; when no thumbnail can be made (not an image, too large, damaged) the answer is 415 `no_thumbnail`. Not recorded in the activity log. |
| `POST /web/v1/spaces/<space>/archives` | Pack `names` under `base` into a zip: the total size is counted first; over the "web zip download limit" the answer is 413 `archive_too_large` (with `limit` and `size`), without disk space `disk_full`, and with an archive of your own already being built 409 `archive_busy`; otherwise 202 with an ID, and packing runs in the background. |
| `GET /web/v1/archives/<id>` | Packing progress: `state` (`building`, `ready`, `failed`), `done`, `total`. Visible only to the person who started it. |
| `POST /web/v1/archives/<id>/ticket` | Once ready, exchange for a one-time download ticket; the file is named `<base name>.zip` (`阿舍雲.zip` for the root). After the download the temporary file is deleted and one `download_archive` entry is recorded. |

- Thumbnails are kept in the settings folder's `thumbs\`; ones unused for 30 days are deleted, and beyond 500 MB in total the least recently used go first; nothing is stored while disk space is below the minimum. Images over 100 million pixels are skipped (checked before decoding).
- Archives are built in `.arthur-drive\tmp\archives`; their whole size is reserved first and counts in the free disk space check like uploads. Names in the zip are UTF-8 (with the UTF-8 flag), files over 4 GB use ZIP64, and already compressed formats (photos, videos, zips) are stored rather than compressed again. Shortcuts and links are not followed.

### Batch log entries and forced updates

- When a whole folder is uploaded or many files are downloaded at once, the client sends `X-Arthur-Batch: <UUID>` and `X-Arthur-Batch-Root: <the whole path, encodeURIComponent-encoded>` with each request (the web's PUT, the app's resumable uploads, the app's download tickets). One person's batch is merged into one `upload_folder` or `download_batch` entry whose path is the batch root, with `count` and `size` in `detail`.
- `min_app_version` (an admin setting, empty or `x.y.z`): requests whose User-Agent is `ArthurDriveApp/<version>` with an older version get 426 `app_too_old` (with `min`). `ping` is never blocked and carries this value, so the app can prompt for an update.

### Storage quota: live adjustments for what passes through, full recounts at set times

- The range is 100–1000 GB with a default of 500 GB, written in exactly one place, `core/rules.py`; the manager asks the service for the range to draw its settings screen, and out-of-range values are rejected. The other adjustable numbers live there too: the free space the disk must keep (default 20 GB), the per-file limit for uploads by others (default 1 GB), the trash retention (default 0 = never purged automatically, you empty it yourself; on upgrade a value still at the old default of 30 days becomes 0), and the two entrances' ports.
- Usage counts every file in the cloud folder, including the trash and uploads in progress (reserved in advance).
- Writes and deletes made through the service adjust usage immediately; at service start, at the start of every awake window, and when you press "recount" the whole folder is counted again, which picks up files you put in directly with File Explorer.
- Files put in directly with File Explorer are not blocked, and cannot be. Going over the quota only makes later uploads through arthur-drive fail (507 `quota_exceeded`, before any content is read). Nothing is deleted automatically, not even the trash to make room: otherwise someone with edit rights could push things out of the trash by filling the space. Setting the quota below current usage is allowed and has the same effect.
- Uploads are also refused when the disk itself has less than 20 GB free (507 `disk_full`), so the whole disk never fills up.
- How long a count takes: on a hard disk, 68,873 files (72 GB) took 24.2 s with a cold cache and 1.0 s with a warm one. Every count writes a log line 「用量掃描完成：N 個檔案，…，花了 X 秒」 (usage scan finished: N files, …, took X s), so you can see how long it takes as the folder grows. At that size, the count at the start of a window finishes before clients first retry (45 s after the window starts, ±20%).

### Awake schedule: absolute-time timers, no polling

- The default is 09:00–24:00 every day (this PC's local time); there can be several windows, and a window may cross midnight (for example 22:00–02:00).
- During a window, `SetThreadExecutionState` (`ES_SYSTEM_REQUIRED`) asks Windows not to sleep, while the display still turns off; outside a window the service lets go and the PC sleeps according to your power settings. Outside the windows, the cloud is still there as long as the PC is awake.
- A transfer in progress keeps the PC awake until it ends, plus 60 seconds: programs and the web app often send one file after another, and letting go in every gap would hold and release once per file. One continuous run of transfers holds it at most 2 hours, so a stuck connection can't keep the PC awake forever.
- At the start of a window, a wake-capable timer ([`SetWaitableTimer`](https://learn.microsoft.com/windows/win32/api/synchapi/nf-synchapi-setwaitabletimer), absolute time, `fResume=TRUE`) wakes the PC from sleep. Windows soon puts a PC that a timer woke, with nobody using it, back to sleep ([System Wake-up Events](https://learn.microsoft.com/en-ie/Windows/Win32/power/system-wake-up-events)), so the service holds it awake the moment it wakes.
- Absolute times instead of relative timeouts: time spent asleep doesn't count toward a relative timeout, so the decision would come late after waking. "The next wake-up" and "the next re-evaluation" (a window ending, a manual extension expiring) each get an absolute-time timer.
- A `SetThreadExecutionState` setting belongs to the calling thread and lapses when that thread ends, so all calls are made by one long-lived thread.
- After the schedule or a manual setting changes (keep awake until, sleep now), the admin entrance wakes that thread to re-evaluate; nothing polls.
- No remote wake-up: Tailscale can't wake a sleeping PC, and Wake-on-LAN needs another always-on device on the same local network ([Tailscale's UpSnap article](https://tailscale.com/blog/wake-on-lan-tailscale-upsnap)). Hence "one long fixed awake window every day" plus the client's local queue.

### Stopping: every way of stopping must shut down cleanly

- The manager stops the service with the admin entrance's `POST /admin/v1/shutdown` (so does the `stop` command), and only kills it if it doesn't exit in time. Ctrl+C in a terminal is `KeyboardInterrupt`; Ctrl+Break and SIGTERM go through a signal handler. All of them run the same shutdown: close the three entrances, stop awake management, and wait up to 30 s for maintenance (which may be counting usage); if it is still running, the database is not closed underneath it but left for process exit.
- Bug hit: on Windows, a main thread blocked in `Event.wait()` does not see Ctrl+C or Ctrl+Break until the wait ends ([CPython gh-74157](https://github.com/python/cpython/issues/74157)). The main thread used to wait until it was woken, and in the end-to-end test the service had still not exited 15 seconds after Ctrl+Break. It now wakes once a second; measured, it exits 0.61 s after Ctrl+C.
- How it's tested: the test opens a new hidden console, runs the service in it, waits until the ports are printed and then 2.5 s of idleness, and only then presses Ctrl+C in that console the way a user would. Pressing right after the port line catches the main thread still running startup code, which handles the signal at once and hides the problem; the delay is not a whole number of seconds because the service wakes once a second, and a whole number would land exactly on a wake-up.

### Downloads: stay awake until the transfer ends

- Range and conditional requests (ETag, Last-Modified) are supported, so the client can resume an interrupted download.
- File responses always carry `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox`, and downloads carry `Content-Disposition: attachment` ([web.dev: securely hosting user data](https://web.dev/articles/securely-hosting-user-data)).
- The PC is held awake during a download and released when the response ends. Bug hit: Werkzeug's `direct_passthrough=True` responses (used by every efficient file stream) hand the body to the server as-is, and the server only calls `close()` on the object it was given ([PEP 3333](https://peps.python.org/pep-3333/)), so cleanup registered with `call_on_close` never runs. As a result, downloads that actually send content (200, 206) never brought the transfer count back to zero, and the PC stayed awake for good; HEAD and 304 worked (Werkzeug wraps those responses differently), so testing only HEAD or conditional requests made it look fine. The cleanup now hangs on the body itself (`ClosingIterator`), and every way a response can end is tested: full download, Range, 304, HEAD, and a client disconnecting mid-download.

### Database: the service is almost the only writer

- SQLite's WAL mode keeps reads and writes from blocking each other; writes take the write lock up front with `BEGIN IMMEDIATE` and wait at most 10 s when busy. All management goes through the admin entrance; only `setup` and `status`, when the service is not running, open the database themselves.
- Bug hit: when several processes open the same new database for the first time at once, the switch to WAL fails immediately, without waiting, if another connection holds the write lock: when waiting could deadlock, SQLite doesn't call the busy handler and returns SQLITE_BUSY right away ([SQLite docs](https://www.sqlite.org/c3ref/busy_handler.html)). Measured with 6 processes opening at once: 23 failures in 120 runs. After retrying the switch until a timeout and creating the tables in a single transaction: 0 failures in 120 runs.
- A database written by a newer version than the program is refused and left untouched.
- When a transaction fails, ROLLBACK runs only if SQLite has not already ended the transaction, so a second error can't mask the original one; a failed COMMIT (for example a deferred foreign key) is rolled back, and the connection stays usable.

### Database backups: recoverable when the database is wiped

- Why: the cloud's files live in the cloud folder, but the cloud folder's location, program keys (hashed), shares, links and people are recorded only in the database. If the database is wiped or replaced, the service behaves as on its first start and asks for a folder again, and every key, share and link stops working. It looked like this happened once (the service said it was not set up yet): the admin commands had been run from a terminal inside an MSIX-packaged desktop app, Windows virtualizes that app's `%LocalAppData%`, so `setup` wrote to a copy only that app could see and the real database the service reads was never changed (see Known limitations).
- How (`backup.py`): two kinds of backup in the settings folder's `backups\`. `latest.db` is saved after every change on the admin entrance to settings, programs, the awake schedule, shares, people, sessions and links (file operations and the trash don't count: the files themselves are in the cloud folder), and also when the service starts and stops, and by `setup` when the service is not running. `daily-<date>.db` is saved at the first chance each day; the last 7 days are kept.
- Copies use SQLite's backup API, which gives a consistent snapshot without stopping the service; backup files use the ordinary journal mode, so the single file is the whole backup.
- Nothing is saved while the database has no cloud folder location: a wiped database must not overwrite a good backup.
- Nor may a database set up again after a wipe: each database gets a `db_id` when it is created (in the `meta` table; restoring from a backup replaces it), and when `latest.db` was saved by a different `db_id` it is renamed to `kept-<time>.db` and kept (the last 5 are kept), and listed among the backups that can be restored. If a backup can be restored, pressing Start on the manager's setup page first asks to confirm not restoring (Cancel is the default).
- Restoring a backup left by a newer version: the backup's database version is checked before anything is written, rather than discovered after it has already been written in.
- Restoring: when the service starts with no cloud folder location in the database but with backups present, the admin overview lists the backups that can be restored (`restore_candidates`), and the manager offers 「從備份還原」 (restore from backup) on its folder-choosing screen (`POST /admin/v1/restore`). It is offered only while the database has no settings, so it never overwrites settings in use, and it accepts only listed backup names, never paths.

### Cloud folder backup: a copy on another disk

- Why: the cloud folder lives on a single disk. If the disk fails, or something is deleted by mistake or by someone it is shared with, there has to be another copy.
- How (`folder_backup.py`): on the manager's Backup page, set a backup location (for example a folder on another disk) and an interval (1 to 168 hours, 1 hour by default). It is **off by default**, and turning it on requires a location; a missing location is created, but its parent must exist (so nothing is created somewhere else when an external disk is unplugged).
- Only changed files are copied: a file is copied when the backup has no copy or its size or modification time differs from the cloud folder's. The modification time is copied along, so the next round can tell the file has not changed. At the start of each round a temporary file is written in the backup folder to see whether it keeps exact modification times: if it does (NTFS), times are compared exactly, so a file saved again within 2 seconds with the same size is copied again; if not (FAT/exFAT only record 2-second times), times within 2 seconds count as equal. If the source changes while it is being copied, the backup copy's time is set an hour earlier so the next round always copies it again. Copying is done in Python (write a temporary file, then rename it into place), using the same test as robocopy's `/XO`.
- Deliberate trade-offs (the owner's decision): **things deleted from the cloud folder stay in the backup**, so mistaken or malicious deletions can be recovered, at the cost of a backup that keeps growing and needs an occasional manual clean-up; **a changed file overwrites the backup copy**, with no old versions kept. When a name in the cloud folder changes from a file to a folder (or the other way round), the old item in the backup is renamed to "name (備份時被取代 <time>)" and kept.
- When a backup runs: the watcher (File Explorer changes, periods the watcher missed) and storage (uploads, moves, deletes and restores through arthur-drive) mark "changed" as soon as anything changes; once per interval the mark is checked, and only if something changed is the whole folder compared and copied. A round with no changes does not touch the disk. Right after the service starts it cannot know what changed while it was stopped, so it always counts as changed. The NTFS change journal (USN journal) is not used because reading it needs administrator rights, and the service runs as the ordinary user.
- The backup location holds two folders: `雲端資料夾\` (the cloud folder's contents; the service's own `.arthur-drive\` is not backed up: what is in the trash was deleted already, and the backup keeps deleted things anyway) and `資料庫備份\` (the database backups from the home folder's `backups\`, so the share and link settings come back along with the files).
- A round keeps the PC awake (like a transfer, at most 2 hours at a stretch); the PC is not woken up just to back up. Files locked by other programs or unreadable go on a failure list (at most 50) and are retried next round; a missing location or a full disk stops the round with the reason. A round that copied or failed writes one activity log entry (`folder_backup`); a round with nothing to do writes none.
- The location cannot be inside the cloud folder, contain it, or overlap the home folder; when it is on the same drive letter as the cloud folder the manager warns (a failing disk takes both copies).
- Prior art: Windows File History also copies only changed files on a fixed schedule (hourly by default) ([Microsoft's description](https://learn.microsoft.com/en-us/training/modules/employ-file-recovery-windows-client/3-explain-file-history)); it keeps old versions, which this backup deliberately does not.
- Admin entrance: `GET /admin/v1/backup` (settings, status, progress, last round's result), `PUT /admin/v1/backup` (`enabled`, `folder`, `interval_hours`), `POST /admin/v1/backup/run` (back up one round now).

### Activity log

- What gets recorded: uploads, deletes, new folders, renames, moves, restores, purges; downloads and previews (only those that actually send content: HEAD and 304 are not recorded, and resuming an interrupted download is a record of its own); web sign-ins and links being opened; rejected requests; and every change made on the admin entrance (settings, programs, shares, links, people, the awake schedule). Kept for 90 days; see them on the manager's 紀錄 (log) page or with `arthur-drive-host events`.
- Requests from the app (User-Agent `ArthurDriveApp/<version> (<Android|Windows|macOS|iOS> …)`) carry `via=app` and the operating system in the record, shown by the manager as 「（App・Android）」 and so on; the log page's 「從外面來的」 (from outside) filter shows only web, link and app actions.
- So that not every request writes to disk: a program's "last seen" time is updated at most once a minute, a session token's "last used" time at most once an hour, and a link's "last opened" time at most once a minute; rejected requests on the public entrance are recorded at most 30 per minute.

### Changes made in File Explorer go into the activity log too

- The service watches the whole cloud folder with `ReadDirectoryChangesW` (`winapi.DirectoryChanges`, overlapped I/O that waits on the stop event at the same time; nothing polls when nothing happens). Adds, modifications, renames, moves and deletes each get an entry, always with the actor `explorer` (shown in the manager as "you (in File Explorer)"): only you, on this PC, can touch the folder directly. The manager's log page can show File Explorer's changes only.
- The service's own writes are not recorded twice: uploads, moves, the trash and new folders register before they act (`OwnWrites.claim`, valid for 10 seconds), and the watcher drops matching events; `.arthur-drive` is skipped entirely.
- Events at the same location within 2 seconds are merged (`explorer.ChangeAggregator`, pure logic with tests): the common "write a temporary file, delete the old one, rename the temporary file" save becomes one "modify" and the temporary file itself is not recorded; a move across folders (reported by Windows as a delete here and an add there) is paired by name within the same batch; items inside a folder are folded into the folder's entry, and more than 20 in one folder in one batch become "added N items".
- When it cannot see, it says so with one entry, "changes during this period were not recorded" (`explorer_missed`): a buffer overflow, the service not running (shut down or stopped; from when watching last stopped to when it starts again), or a watcher error. Changes in File Explorer also make the folder-limit usage recount.

### The trash: File Explorer deletes keep a copy too

- Deletes through arthur-drive (the web app, programs, the manager, overwritten old versions) go to arthur-drive's trash. Deletes in File Explorer still go to the Windows Recycle Bin, and the service also **copies** them into arthur-drive's trash (`recycle.RecycleKeeper`): restoring always comes from arthur-drive's trash, so arthur-drive never reaches outside its own area.
- How the content is found: when the watcher sees a File Explorer delete it hands it to the copying thread (a queue; when idle it waits on the queue and never polls, and copying a large folder does not hold up the watcher). That thread looks in `$Recycle.Bin\<user SID>` on the cloud folder's drive for the `$I`/`$R` pair with the same original location and the deletion time closest to when the watcher saw it, within 10 minutes (`$I` formats 1 and 2; nothing in `$I` matches an ID from the watcher, so location plus time is all there is). If the Recycle Bin hasn't written it yet it looks again every 2 seconds, up to 3 times. Folders are copied whole.
- The Recycle Bin is only read: nothing in it is renamed, deleted, emptied or restored from it. The copy is written to the temporary area first and renamed into the trash once complete; the trash entry's deletion time is the one recorded in `$I`, and who deleted it is `explorer`. The same `$I` is never copied twice.
- When nothing is found, no copy is kept and nothing is shown: Shift+Delete, files too large deleted permanently, and deletes while the service was not running never reach the Recycle Bin. No copy is kept either when it would leave less free disk space than the "keep at least" setting. Copies count toward the quota (the trash always has): a File Explorer delete was never subtracted from the recorded usage (that waits for a recount), so keeping the copy doesn't add it either and the two balance out; going over the quota doesn't stop a copy being kept.
- Restoring (`POST /admin/v1/deleted/restore`; the list is `GET /admin/v1/deleted`): missing parent folders are recreated; an item with the same name already at the original location gives 409 `exists` with a suggested new name (`suggested_name`, such as "報告 (救回).docx"), and sending again with `rename: true` restores under that name; an item already purged from the trash gives 410 `gone`.
- Restoring from the activity log (`POST /admin/v1/events/<id>/restore`): deletes and overwrites through arthur-drive are found by the trash id in the entry; a File Explorer delete looks for a copy of the same location within 10 minutes of the deletion time, and when there is none the answer explains the likely reasons (Shift+Delete, too large and deleted permanently, the trash was emptied). An entry for many items deleted at once in File Explorer (`delete_many`) is restored item by item from the trash page.
- The trash is not purged automatically by default (the owner's decision), and still counts toward the quota: otherwise someone with edit rights could fill the disk by uploading and deleting over and over.

### File type names

- Every listing item (`list_dir`, `describe`) has a `type_name`: "資料夾" for folders, and for files the word in File Explorer's "Type" column (`SHGetFileInfoW` with `SHGFI_USEFILEATTRIBUTES | SHGFI_TYPENAME`, which looks at the extension only and never reads the file, cached per extension), "檔案" without an extension, and "XYZ 檔案" for an unregistered extension, as File Explorer writes it. The web app and the manager show the same word; all three entrances' listings carry it (the client module doesn't use it).

### Building the executable

- PyInstaller builds one folder (onedir), not a single file (onefile): a single file unpacks the whole bundle into a temporary folder at every start, which is slow, gets rescanned by antivirus every time, and leaves the temporary folder behind when killed, while this service runs all the time and is restarted when it crashes.
- A console program: the manager reads the handover lines from standard output (no console window is shown when it starts).
- UTF-8 mode (the same as `python -X utf8`, which development uses too): cloud folder paths, file names and logs may all contain Chinese; without it, `open()` without an explicit encoding and child process output use the system code page (cp950 on Traditional Chinese Windows).
- No UPX compression: it saves little space, and compressed executables are more often flagged by antivirus.
- The file description (「阿舍雲服務」, shown in Task Manager) and the version are written into the executable; the version is read from `arthur_drive_host/__init__.py`, so it always matches what the service reports. The icon is the same as the manager's, with a copy in `packaging\arthur-drive-host.ico` (the projects will become separate repos, so it can't read the manager's file).
- `packaging\smoke_test.py`: starts the built executable with a temporary settings folder (whose path deliberately contains Chinese), hands over the token in an environment variable, reads the ports from standard output and stops it through the admin entrance, just as the manager does, confirming all three entrances start and stop. Antivirus may scan a freshly built executable in full on its first start, so the start-up timeout is 180 seconds.
- The full check is running the end-to-end tests against the built executable (set `ARTHUR_DRIVE_TEST_HOST_EXE`, see the Setup Guide). The installer is produced by the manager's build script, which first syncs the venv with `requirements-build.txt` (PyInstaller bundles the versions installed in the venv, not the ones written in the requirements files), builds, runs the smoke test, and then puts the result in the installer.

### Prior Art

| Source | What they ran into / learned | How it's used here |
|---|---|---|
| [shettyhari/Personal-cloud-storage](https://github.com/shettyhari/Personal-cloud-storage) | Windows PC + Python service + `tailscale serve`: binding to 127.0.0.1 means no firewall changes; when the PC sleeps the cloud is offline, and the interface should say so | Same topology; the client and the web app treat offline as an explicit state |
| [talawyd/personal-nas-setup](https://github.com/talawyd/personal-nas-setup) | Turn on device approval and two-factor sign-in, watch for key expiry; a backup reachable over the network can be destroyed along with the original | The Setup Guide disables key expiry; a reminder that the cloud folder has no redundancy |
| [Tailscale: Wake-on-LAN with UpSnap](https://tailscale.com/blog/wake-on-lan-tailscale-upsnap) | Tailscale can't wake a sleeping PC; it takes an always-on device on the same LAN | Fixed awake window + client queue, no remote wake-up |
| [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) and [Serve](https://tailscale.com/kb/1312/serve) docs | Public ports can only be 443, 8443, 10000; `--bg` survives reboots; Funnel traffic carries no identity headers | Public entrance on 443, private on 8443; identity headers not trusted |
| Funnel surveys by [tprynn](https://tprynn.github.io/2023/07/10/tailscale-funnel-scanning.html) and [Attack Research](https://www.attackresearch.com/post/private-until-it-isn-t-frictionless-exposure-via-tailscale-funnels) | Host names land in Certificate Transparency logs; thousands of nodes were listed, and some had whole directories exposed | Assume everyone knows the public entrance address: nothing can be listed without signing in, global rate limits, unguessable codes for links, a master switch; rename the machine first; `doctor` checks the private entrance is not on Funnel |
| Syncthing's [REST](https://docs.syncthing.net/dev/rest.html) and [FAQ](https://docs.syncthing.net/users/faq.html) | A local admin interface needs a key too, plus a Host header check, so malicious web pages can't use the browser to call it | Done the same way on the admin entrance, which also refuses requests carrying Origin |
| [Google: verify the ID token](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token) | The ID token expires in about an hour; it proves "signed in now", not a long-term pass | Verified once at sign-in, then the service's own session token; permissions checked on every request |
| Werkzeug `safe_join` and FileBrowser vulnerabilities (links above) | Framework path checks and the path and sharing features of file services are where things break most | A strict path layer of our own; one authorization gate for every route; public links read-only; every case as a test |
| [Flask docs: Waitress](https://flask.palletsprojects.com/en/stable/deploying/waitress/) | The whole request is received before the application sees it | Streaming cheroot instead; check the key and the space first |
| [web.dev: securely hosting user data](https://web.dev/articles/securely-hosting-user-data) | Uploaded files on the site's own origin become an attack vector; recommends `nosniff`, forced download, `Content-Security-Policy: sandbox` | Added to every file response; the web app lives on a different origin |
| rclone's `.partial` files (links above) | Half a file must never appear in the final location; handle name collisions and leftover temporary files | Temporary area → verify → atomic rename; temporary files cleared at start and in maintenance |
| Microsoft docs: [SetWaitableTimer](https://learn.microsoft.com/windows/win32/api/synchapi/nf-synchapi-setwaitabletimer), [System Wake-up Events](https://learn.microsoft.com/en-ie/Windows/Win32/power/system-wake-up-events) | A timer can wake the PC from sleep; a PC that woke by itself soon sleeps again unless something holds it | Wake with a timer and hold at once |
| [CPython gh-74157](https://github.com/python/cpython/issues/74157) | Lock waits on the Windows main thread don't see Ctrl+C | Wake once a second |
| [SQLite: busy handler](https://www.sqlite.org/c3ref/busy_handler.html) | When waiting could deadlock, SQLite returns SQLITE_BUSY without waiting | Retry the WAL switch ourselves |

### File Structure

```
arthur-drive-host/
├── pyproject.toml              package settings (dependencies give minimum versions only)
├── requirements.txt            packages for running, every version pinned
├── requirements-dev.txt        for development and tests (adds pytest and the client module)
├── requirements-build.txt      for building the executable (adds PyInstaller)
├── pytest.ini
├── conftest.py                 shared test fixtures: fake clock, fake free disk space, temporary folders
├── packaging/
│   ├── arthur-drive-host.spec  PyInstaller settings
│   ├── arthur-drive-host.ico   the icon (the same as the manager's)
│   └── smoke_test.py           smoke test after building
├── src/arthur_drive_host/
│   ├── cli.py                  commands: serve and the management commands that go through the admin entrance
│   ├── service.py              assembles the parts into one service; the three entrances, maintenance, runtime.json
│   ├── server.py               cheroot, listening on 127.0.0.1 only; CloseAwareGateway
│   ├── api_admin.py            admin entrance /admin/v1
│   ├── api_program.py          private entrance /api/v1
│   ├── api_web.py              public entrance /web/v1
│   ├── api_common.py           shared by the three entrances: error format, sending files
│   ├── access.py               shares, links (public / unlisted), people, and the one authorization function
│   ├── explorer.py             watching the cloud folder: File Explorer's changes go into the activity log
│   ├── recycle.py              the trash: copying File Explorer deletes from the Recycle Bin, and restoring
│   ├── filetypes.py            file type names (File Explorer's "Type" column)
│   ├── folder_quota.py         folder limits for editable links: usage, reservations, checks
│   ├── protect.py              encryption of link codes (Windows DPAPI)
│   ├── auth_google.py          verifying Google ID tokens
│   ├── sessions.py             the web app's session tokens
│   ├── limits.py               the public entrance's rate limits, the cap on rejection records, one-time download tickets
│   ├── authz.py                programs and keys
│   ├── storage.py              upload, download, delete, rename, move, trash, usage
│   ├── core/paths.py           path safety layer
│   ├── core/rules.py           awake schedule, permissions, quota and thresholds (pure calculation)
│   ├── awake.py                awake management
│   ├── winapi.py               Windows APIs called through ctypes
│   ├── db.py                   SQLite and the activity log
│   ├── backup.py               database backups and restore
│   ├── folder_backup.py        cloud folder backup (copies to another location)
│   ├── settings.py             reading and writing settings
│   ├── home.py                 where the service keeps its own data
│   ├── logs.py                 service log
│   ├── tailscale.py            Tailscale checks (read-only)
│   └── timeutil.py             time: UTC in the database and API, local time for the schedule
└── tests/
    ├── test_*.py               unit and integration tests
    └── e2e/                    real service on temporary ports, real client module and real HTTP connections; Ctrl+C in a console
```

### Known Limitations

- Only run and tested on Windows 10/11. Awake management, wake timers, POSIX-semantics renames and file IDs rely on Windows and NTFS.
- The service is started by the manager after you sign in to Windows: after a reboot the cloud is offline until someone signs in (Windows' automatic sign-in after updates can fill that gap; `doctor` reminds you). The wake timer only exists while the service runs.
- Shutdown (including the "Fast Startup" kind) is not woken by timers; only sleep is.
- With no awake windows, maintenance runs only at service start.
- The service doesn't convert paths to NFC. The client module and the web app do before sending (macOS file names are NFD); the manager keeps names as they are on disk, as File Explorer does; programs calling the API directly have to convert themselves, or one name can have two spellings.
- A crash in the middle of an overwrite (the trash hard link made, the new file not yet swapped in) counts the old file twice in usage until the next recount.
- When a PUT is rejected before its content is read, the server closes the connection right after the response (cheroot doesn't read the rest of the body before closing), so the client occasionally misses the rejection and only sees the connection drop. The pre-upload check catches almost every case; this only happens when the space runs out between the two steps.
- Anonymous requests on the public entrance are counted per visitor address (120 a minute per address), plus a global limit (600 a minute). The address is the rightmost `X-Forwarded-For` value, trusted only when the request comes from this computer (Tailscale's proxy); how Funnel actually sends that header has not been tested live. If Funnel sends none, every visitor counts as the same address, which is the same as the old global-only limit: while someone keeps sending anonymous requests, people not yet signed in are blocked for the moment (people already signed in and requests with a valid link are unaffected).
- Batch uploads and batch downloads are merged into one log entry using an in-memory map (kept for 24 hours): if the service restarts mid-batch, later files are merged into a new entry.
- Web zip downloads: one archive at a time per person; a finished archive not downloaded within 1 hour is deleted; a service restart loses archives being built or not yet downloaded, so they have to be requested again.
- One-time download tickets live only in memory, so a service restart invalidates every unused ticket (they only last 60 seconds anyway).
- Renames and moves directly in File Explorer: if two files swap names, a file's share stays with the name (the watcher corrects it by file ID while the service runs, but not when it was not running); a file saved and then renamed while the service was not running has a stale recorded ID and is disabled. Folders have neither problem. Shares and links an earlier version already disabled are not revived.
- File Explorer's changes: for 10 seconds after the service registers one of its own writes, changes another program makes at the same location are taken as the service's own and not recorded; many items deleted at once are recorded as one entry, so restore them one by one from the trash page; merging temporary-file renames looks at events within 2 seconds, so a very slow save may be recorded as a delete plus an add.
- The copy of a File Explorer delete is the Recycle Bin item at the same location closest in time; if the same location was deleted several times within 10 minutes, the copy may be from a different delete.
- The real speed of large transfers through Funnel has not been measured.
- The part of `doctor` that parses Tailscale's state was written from the fields of `tailscale status --json` and `tailscale serve status --json` and hasn't been checked against real output from every version.
- Editable links: disabling a link, switching it to view-only, lowering the folder limit or turning off the public entrance's master switch after an upload has started lets that upload finish; later requests follow the new settings. The same goes for a program's "allow from the internet" and the space limit.
- Folder limits: files put straight into the folder with File Explorer count after up to 60 seconds. A re-upload identical to the file already there is not counted only when it carries a checksum (`X-Arthur-Sha256`); the web app does not compute checksums in the browser, so near the limit, re-uploading the same file from the web app is refused too.
- Writes through arthur-drive during a usage scan are added back after the scan; the few the scan already saw are counted twice until the next scan.
- If, after the database was wiped, Start is pressed on the setup page instead of Restore, the old `latest.db` is renamed to `kept-<time>.db` and kept (the new database does not overwrite it), but once set up the manager no longer offers a restore: to restore, stop the service and copy that backup to `arthur-drive.db` in the settings folder (delete `-wal` and `-shm` first).
- Running admin commands or the service from an MSIX-packaged app (such as a terminal built into some desktop apps) makes Windows virtualize `%LocalAppData%`: what it writes to the settings folder only that app can see (under `%LocalAppData%\Packages\<package>\LocalCache\Local\ArthurDrive`), and when reading, that copy hides the real files. Use an ordinary terminal or the manager to manage the real settings, or point `--home` outside `%LocalAppData%`.
- Cloud folder backup: off by default, and until it is turned on there is only the copy on one disk. The backup does not follow deletions, so it keeps growing and needs manual clean-up; changed files are overwritten, so a bad edit cannot be undone from the backup. "Same disk" only compares drive letters, so two partitions of one physical disk get no warning. A file being written can be copied half-written (if the file changed during the copy it is marked changed and copied again next round). When the service stops in the middle of a large file, it waits at most 10 seconds, and the unfinished temporary file (`.arthur-backup-*.tmp`) stays in the backup location.

## Part A. How it normally runs: leave it to the manager

Once the manager is installed (its installer already includes this service's executable), you don't need the rest of this guide: the manager starts the service after you sign in to Windows and restarts it if it crashes, asks you to choose the cloud folder on first run, and handles settings, program keys, shares and links on its screens. Installation and the Tailscale steps are in the Setup Guide of the outer README.

To look at or manage things from the command line, give commands to the installed executable directly, for example:

```powershell
& "$env:LOCALAPPDATA\Programs\ArthurDrive\host\arthur-drive-host.exe" status
```

The command finds the service the manager started and works through its admin entrance (the available commands are in Part E).

## Part B. Requirements (running from source or developing)

- Windows 10 or 11 (64-bit).
- Python 3.12. If you don't have it: `winget install Python.Python.3.12`, or download it from python.org. Afterwards `py -3.12 --version` must print a version.

## Part C. Installing from Source

### 1. Create a virtual environment

A virtual environment is a copy of Python and packages just for this project, installed in the `.venv` folder, without affecting other programs on the PC. The commands below call the versions under `.venv\Scripts\` directly, so there's no need to "activate" it first.

```powershell
cd arthur-drive-host
py -3.12 -m venv .venv
```

### 2. Install the packages

To run the service only:

```powershell
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pip install -e .
```

For development or running the tests (adds pytest and the neighbouring `arthur-drive-client`):

```powershell
.venv\Scripts\python -m pip install -r requirements-dev.txt
```

For building the executable (adds PyInstaller):

```powershell
.venv\Scripts\python -m pip install -r requirements-build.txt
```

The `requirements*.txt` files pin every package version; `pyproject.toml` only gives minimum versions (Werkzeug's `safe_join` before 3.1.6 has known bypasses on Windows).

## Part D. Running from the Command Line, without the Manager

Don't do this while the manager is running: only one service may run per settings folder, and a second one tells you straight away that one is already running.

### 1. Choose the cloud folder

```powershell
.venv\Scripts\arthur-drive-host setup --data D:\ArthurDrive
```

The folder is created if it doesn't exist (its parent must exist). The private entrance's port defaults to 47421; add `--port <port>` to change it. Change the public entrance's port (default 47422) with `settings set public_port <port>`.

### 2. Start the service

```powershell
.venv\Scripts\arthur-drive-host serve
```

- Once `ARTHUR_DRIVE_STATE=running` and the two entrances' ports are printed, it is listening.
- Press Ctrl+C to stop, or run `arthur-drive-host stop` in another terminal.
- For tests, or if you don't want the service to manage sleep, add `--no-power-management`: no holding awake, no waking the PC, everything else as usual.

### 3. Create a program and its key (the service must be running)

```powershell
.venv\Scripts\arthur-drive-host app add diary --key-file diary.key
```

- Program names use letters, digits, `-` and `_`, up to 40 characters, starting with a letter or digit. The name appears in the log and sets the default root folder `apps\diary`. To let it reach the whole cloud folder use `--root /`; for another location, `--root other/folder`.
- The key appears only this once. `--key-file` writes it to a new file instead of printing it (an existing file is not overwritten); without it, the key is printed. Delete the file after setting up the client.

### 4. Settings for the web app (the service must be running)

```powershell
.venv\Scripts\arthur-drive-host settings set owner_email <your Google account>
.venv\Scripts\arthur-drive-host settings set google_client_id <client ID>.apps.googleusercontent.com
.venv\Scripts\arthur-drive-host settings set web_url https://<account>.github.io/<repo>/
.venv\Scripts\arthur-drive-host settings set public_enabled on
```

How to prepare the Google client, GitHub Pages and Funnel is in the Setup Guide of the outer README. `settings` without an action lists every setting with a description.

### 5. Check

```powershell
.venv\Scripts\arthur-drive-host doctor
.venv\Scripts\arthur-drive-host status
```

`doctor` checks that the service responds, Tailscale (installed, connected, MagicDNS, HTTPS certificate, key expiry), the private entrance (whether port 8443 forwards to the service and has not been made public by mistake), the public entrance (whether Funnel on port 443 forwards to the service, plus one connection to it from this PC), the wake timer, the web sign-in settings, and Windows' automatic sign-in after updates; when the service is not running, it only checks Tailscale. It only reads state and changes nothing. `status` shows the cloud folder, usage, trash, the awake schedule and the current decision, and the programs.

## Part E. Management Commands

All are `arthur-drive-host <command>` (`.venv\Scripts\arthur-drive-host` when running from source). Except for `serve`, `setup`, `status` and `doctor`, they need the service running (they go through its admin entrance). The global option `--home <folder>` selects the service's settings folder.

| Command | What it does |
|---|---|
| `serve [--port <port>] [--public-port <port>] [--admin-port <port>] [--no-power-management]` | Start the service (port 0 lets the system pick a free one; the admin entrance uses 0 by default) |
| `stop` | Stop the running service |
| `setup --data <folder> [--port <port>]` | First-time setup: the cloud folder and the private entrance's port |
| `status` | Current state |
| `doctor` | Check the service, Tailscale and both entrances |
| `settings [show]` | List the settings with descriptions |
| `settings set <name> <value>` | Change one setting (`-` clears a text setting). Names: `quota_gb`, `min_free_disk_gb`, `others_file_limit_mb`, `trash_retention_days`, `private_port`, `public_port`, `data_root`, `owner_email`, `google_client_id`, `app_client_ids` (comma-separated), `web_url`, `web_origins` (comma-separated), `public_enabled` (`on`/`off`) |
| `app add <name> [--root <folder>] [--key-file <file>]` | Create a program and its key |
| `app list` | List programs, key prefixes, status, whether they may connect from the internet, last seen time and client version |
| `app disable <name>` / `app enable <name>` | Disable (the next request is rejected) / enable again |
| `app public-on <name>` / `app public-off <name>` | Allow / stop allowing this program to connect from the internet (the public entrance) |
| `app rotate-key <name> [--key-file <file>]` | Issue a new key; the old one stops working at once |
| `app remove <name> --yes` | Delete the program's settings and key (the files it saved stay: a program added later with the same folder can read them; when adding a program, the manager asks first if the folder already has items or overlaps another program's folder) |
| `quota [<GB>]` | Show or change the storage quota (100–1000, default 500) |
| `usage [--rescan]` | Show usage; `--rescan` counts the whole cloud folder now |
| `schedule [<window> …] [--none]` | Show or change the awake windows, e.g. `schedule 09:00-24:00`, `schedule 07:00-09:00 18:00-24:00` |
| `awake until <time>` | Stay awake until a time (e.g. `02:00`; if already past, that time tomorrow) |
| `awake sleep-now` | Stop holding for the rest of this window; the PC may sleep per its usual settings |
| `awake clear` | Cancel manual settings and follow the windows again |
| `trash list` | List the trash |
| `trash restore <id> [--to <location>]` | Restore; if something already occupies the original location, use `--to` to restore elsewhere |
| `trash empty --yes` | Permanently delete everything in the trash |
| `share add <location> <Google account> [--role viewer\|editor]` | Share a file or folder with a Google account (viewer by default) |
| `share list` | List shares (including disabled ones and why) |
| `share remove <id>` | Revoke |
| `link add <location> [--days <days>] [--no-expiry] [--signed-in] [--edit [--quota-mb <MB>]]` | Create a link (public, expiring after 30 days and view-only by default; `--signed-in` makes it unlisted, needing a sign-in; `--edit` lets whoever has it and signs in upload and delete, folders only and always unlisted, with a folder limit of 1024 MB by default) |
| `link list` | List links (public or unlisted) |
| `link disable <id>` / `link enable <id>` / `link remove <id>` | Disable / enable again / delete a link |
| `events [--limit <n>] [--actor <identity>] [--action <action>] [--search <text>]` | Recent activity log entries (30 by default). Identities look like `admin`, `app:diary`, `web:someone@gmail.com` |

Changing a share's role, reapplying a disabled share, disabling a person entirely and revoking sign-ins are done in the manager.

## Part F. Environment Variables

| Variable | Required | Description |
|---|---|---|
| `ARTHUR_DRIVE_HOST_HOME` | No | The service's settings folder (database, logs, runtime.json). Precedence: the `--home` option > this variable > `%LocalAppData%\ArthurDrive`. The manager always passes `--home` explicitly when it starts the service |
| `ARTHUR_DRIVE_ADMIN_TOKEN` | No | `serve` uses this as the admin entrance's token (at least 32 characters) and removes it from the environment after reading it. The manager hands over the token this way; without it the service generates one |
| `ARTHUR_DRIVE_TEST_HOST_EXE` | No | For the end-to-end tests only: set to a built executable to make the tests run the service from it |

## Part G. Running the Tests

```powershell
.venv\Scripts\python -m pytest
```

- A full run takes about 2 minutes, most of it the end-to-end tests (`e2e`): a real service on temporary ports, the real client module and real HTTP connections, including pressing Ctrl+C in a hidden console.
- Only the fast ones: `.venv\Scripts\python -m pytest -m "not e2e"`.
- Tests marked `windows` use features only Windows has (APIs, junctions, 8.3 short names) and are skipped automatically elsewhere.
- Tests only use temporary folders and never touch your real cloud folder or `%LocalAppData%\ArthurDrive`.

## Part H. Building the Executable

Normally this is done together by the manager's `packaging\build_installer.bat` (see the manager's README). To build this service on its own:

```powershell
.venv\Scripts\python -m pip install -r requirements-build.txt
.venv\Scripts\python -m PyInstaller packaging\arthur-drive-host.spec --noconfirm
.venv\Scripts\python packaging\smoke_test.py dist\arthur-drive-host\arthur-drive-host.exe
```

The first line brings the venv in line with the pinned versions (PyInstaller bundles what is installed in the venv). The result is in `dist\arthur-drive-host\` (take the whole folder). The build only counts as good once the smoke test prints that it passed. To run the full end-to-end tests against the built executable:

```powershell
$env:ARTHUR_DRIVE_TEST_HOST_EXE = (Resolve-Path dist\arthur-drive-host\arthur-drive-host.exe).Path
.venv\Scripts\python -m pytest -m e2e
Remove-Item Env:ARTHUR_DRIVE_TEST_HOST_EXE
```

Antivirus real-time scanning occasionally grabs the executable while PyInstaller is still writing it (`PermissionError` and the like); just run it again. `build_installer.bat` retries three times by itself.
