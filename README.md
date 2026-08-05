# cm-catelog-crawler

抓取 [webcatalog.circle.ms](https://webcatalog.circle.ms/circle/list) 的社团列表数据。

接口：`GET https://webcatalog.circle.ms/api/v3/Circle/Search`

## 快速开始

```bash
pip install -r requirements.txt
```

1. Chrome 登录后打开 <https://webcatalog.circle.ms/circle/list?pay=0&favoriteMemo=0>
2. F12 → Network → 刷新 → 找到 `Search?...` 请求 → 右键 **Copy → Copy as cURL (bash)**
3. 整段粘贴进 `request.curl`（照抄即可，不用改任何东西；格式见 `request.curl.example`）
4. 跑：

```bash
python crawler.py run --event-id 230
```

产物在 `out/event230/`：

| 文件 | 说明 |
| --- | --- |
| `pages/page_0001.json` … | 每页原始 API 响应，断点续传就靠它 |
| `circles.jsonl` | 合并去重后的记录，一行一个社团 |
| `circles.csv` | 扁平化表格（UTF-8 BOM，Excel 可直接打开） |

命令：`fetch` 只下载、`merge` 只合并、`run` 两步都做（默认）。

## 浏览页面

```bash
python build_site.py
```

生成 `site/`，**双击 `site/index.html` 就能用**，不用起服务器（数据用 `<script>` 加载而不是
`fetch`，所以 `file://` 下不受 CORS 限制）。

- `core.js` ≈ 3 MB：筛选和列表用的字段，先加载，界面秒开
- `detail.js` ≈ 16 MB：图片地址和新刊信息，后台再加载，只有详情面板用得上

功能：

| | |
| --- | --- |
| 搜索 | 社团名 / 作者名，可切"全部 / 只搜社团名 / 只搜作者名"。**假名不分平片、全半角自动归一** —— `ドラゴン`、`どらごん`、`ﾄﾞﾗｺﾞﾝ` 结果一致 |
| 筛选 | 日期（1日目土 / 2日目日）、地区（東 / 西 / 南）、ホール、ブロック、ジャンル、**是否双摊位** |
| 联动 | 四个下拉是分面筛选，会按其它条件重新统计。选了東地区就只列東的 61 个 ブロック，不会把西的 ひらがな 块混进来 |
| 排序 | 配置顺（日→東西南→ホール→ブロック→スペース）/ 社团名 / 作者名 / 新刊数 |
| 详情 | 摊位、双摊位、ジャンル码、占用格位、wcid/circlemsId、最后更新、WebCatalog 详情页链接、サークルカット、新刊通贩（メロンブックス / pixiv / DLsite 等的标题与直链，R18 有标记） |
| 导出 | 把当前筛选结果导成 CSV |
| 快捷键 | `/` 聚焦搜索、`↑` `↓` 切换社团、`Esc` 关详情 |

21095 条用了虚拟列表，滚动和筛选都是即时的。

> **图片默认不加载**，右上角有开关。サークルカット 来自 webcatalog.circle.ms，
> 需要浏览器有登录态，而且**会消耗站点的访问额度** —— 一次展开几十张图很可能把你的浏览配额打光。
> 外部通贩的缩略图来自 pixiv / メロンブックス 等，部分站点禁止外链，未必能显示，但链接一定可用。

## 两个限制，以及脚本怎么应对

### 1. 需要 Cookie **和** Bearer token

接口两者都要，缺一个返回 401。所以推荐直接粘贴整段 curl —— Cookie、`authorization`、
`user-agent`、`sec-ch-ua` 等请求头一次性全带上，不用手工拆。

`request-id` / `traceparent` 这两个追踪头脚本会丢掉并**每次请求重新生成**，
避免 200 多个请求共用同一个追踪 ID。

凭据有时效。中途失效时脚本会立刻停下并提示重新复制 curl，已下载的分页保留，
覆盖 `request.curl` 后重跑同一条命令即可续抓。

> `request.curl` 含登录凭据，已在 `.gitignore` 里，别提交、别外传。

### 2. 浏览时长限制（看约 3 分钟要等约 5 分钟）

超时后接口开始对所有请求返回 401。脚本从两头处理：

- **主动排班**：连续访问 `--work` 秒（默认 150，留了安全余量）就自己进入
  `--cooldown` 秒（默认 300）的冷却，尽量别触发限制。
- **被动兜底**：万一还是吃了 401，且此前已经成功过，就判定为浏览限制而非凭据失效，
  自动冷却后继续；如果冷却完又被拦，说明冷却时长不够，会**逐次加长**（×1.5，最多 4 档），
  而不是直接放弃。连续 `--limit-retries`（默认 3）次加长冷却都无效，才判定凭据过期。
- 反过来，**第一个请求**就 401 则直接判定凭据无效并立即退出，不浪费 5 分钟去冷却。

冷却期间所有线程一起暂停，控制台会打印恢复时刻。Ctrl+C 可随时中断，下次接着跑。

另外还有常规限速：`--concurrency 2` + 全局最小间隔 `--delay 1.0` 秒（带 ±15% 抖动）；
遇到 429/5xx 按 `Retry-After` 或指数退避重试，并永久调高全局间隔（`--penalty`，上限 30 秒）。

## 数据结构（已实测）

响应顶层：

```json
{ "status": 200, "sort": "Space", "skip": 0, "count": 100, "maxcount": 21109, "circles": [ … ] }
```

注意 **`maxcount` 才是总数**（C107 是 21109 个社团 ≈ 212 页），顶层 `count` 只是本页条数。
脚本用 `maxcount` 推算总页数，并在末页仍是满的时候继续往后探测，防止总数被低估而漏抓。

单条记录字段：

| 字段 | 示例 | 说明 |
| --- | --- | --- |
| `wcid` | `23002128` | WebCatalog 社团 ID，去重主键 |
| `circlemsId` | `10030286` | circle.ms 侧 ID |
| `name` / `writer` | `一年戦争` / `春夏秋冬 鈴` | 社团名 / 作者名 |
| `day` / `hallNumber` / `block` / `space` | `1` / `1` / `ア` / `01a` | 日期与摊位 |
| `location` | `土-東ア01ab` | 拼好的位置字符串 |
| `genre` | `336` | 分类代码 |
| `is2SP` / `isMain` | `true` | 是否双摊位 / 是否主摊 |
| `geoKeys` | `["1/ア01a", "1/ア01b"]` | 占用的格位 |
| `circleImages` / `webCircleImages` | `[{image_url, image_low_url}]` | 图片路径（**相对路径**，前面拼 `https://webcatalog.circle.ms` 才能访问） |
| `externalNewImages` | `[{imageId, serviceId, workId, caption, imageUrl, linkUrl, ageLimit, …}]` | 外部通贩（melonbooks 等）新品 |
| `movies` / `promotionalImages` / `publishingBookInfos` | `[]` | 多数为空 |
| `updateId` / `lastUpdateAt` / `rankingScore` | | 更新与排序用 |

CSV 里嵌套对象展开成 `a.b` 列，标量数组用 `|` 连接，对象数组存成 JSON 字符串；
核心字段排在前面。原始响应完整保留在 `pages/`，解析逻辑改了只需重跑 `merge` 或
`build_site.py`，不用重新请求。

`location` 的构成是 `{曜日}-{地区}{ブロック}{スペース}`，例如 `土-東ア01ab`。
`day` 1=土曜、2=日曜；地区（東/西/南）要从 `location` 取，`hallNumber` 是地区内的馆号。
三个地区的 ブロック 编号体系不同：東用カタカナ和全角大写字母、西用ひらがな、南用全角小写字母。

`genre` 只有数字代码（如 `336`），接口没返回名称，页面里按代码展示。

## 常用参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--event-id` | `230` | 活动 ID |
| `--count` | `100` | 每页条数 |
| `--sort` | `1` | 排序方式 |
| `--genres` / `--blocks` / `--area` | 空 | 对应 `genresCsv` / `blocksCsv` / `area` |
| `--keyword` | 空 | 关键字搜索（非空时才带上该参数） |
| `--pay` / `--favorite-memo` | 关 | 对应 `canUseElectronicPayment` / `favoriteMemo` |
| `--work` / `--cooldown` | `150` / `300` | 浏览时长排班，`--work 0` 关闭主动冷却 |
| `--concurrency` / `--delay` | `2` / `1.0` | 并发数 / 全局最小请求间隔 |
| `--limit-retries` | `3` | 单页最多因浏览限制冷却几次 |
| `--start-page` / `--end-page` | `1` / 自动 | 不指定 `--end-page` 时按 `maxcount` 推算 |
| `--force` | 关 | 忽略已下载的分页，全部重下 |
| `--curl-file` / `--out` | `./request.curl` / `./out` | |

先抓 3 页试水：

```bash
python crawler.py fetch --end-page 3
```

被限得厉害就串行慢跑：

```bash
python crawler.py fetch --concurrency 1 --delay 3 --work 120 --cooldown 360
```

## 备用：不用 curl 文件

也可以用 `cookie.txt`（见 `cookie.txt.example`）配合环境变量：

```bash
CIRCLEMS_COOKIE='...'   # 或写进 cookie.txt
CIRCLEMS_TOKEN='Bearer ...'
```

两个都得给 —— 只给 Cookie 会 401。
