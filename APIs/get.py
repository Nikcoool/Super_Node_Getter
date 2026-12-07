"""Super_Node_Getter 订阅抓取脚本（修复版）。

修复内容
1. 只抓「当天」：上游并非每天发布，当天 404 时全线抓不到且静默退出，
   表现为「快一周没更新」。 -> 改为按日期倒序回退 LOOKBACK_DAYS 天。
2. cg0 因 GBK 解码 UTF-8 中文注释抛 UnicodeDecodeError，异常被外层 try
   整体吞掉，文件长期 0 字节。 -> 多编码探测，解码永不致命。
3. 上游 525 报错页 / 404 页被当成正常内容写入（如 sc4.yaml 只有
   "error code: 525"）。 -> 加内容校验，不合格绝不覆盖已有好文件。
4. 抓取失败完全静默，无人知道哪天没更新。 -> 输出逐项结论并写入
   Actions step summary。

写盘策略：sc 规范化为 UTF-8 YAML（与原仓库格式一致，避免排版伪 diff），
cg 原样写字节（保留上游内容，零虚假变更）。产物文件名不变
（cg0..cg4 / sc0..sc4），已有订阅地址无需修改。
"""

import base64
import os
import re
import sys
import warnings
from datetime import datetime, timedelta

import requests
import yaml

warnings.filterwarnings("ignore")
try:  # 避免 urllib3 的 InsecureRequestWarning 干扰日志
    import urllib3

    urllib3.disable_warnings()
except ImportError:  # pragma: no cover
    pass

# 上游不是每天都发布，回退天数越多越稳，但太旧的内容意义不大。
LOOKBACK_DAYS = 7
# 报错页/空壳通常只有几十字节，正常订阅至少上百字节。
MIN_BYTES = 120
# 至少要有一个可用节点，否则视为报错页。
MIN_NODES = 1
# 明确出现的垃圾标记。
BAD_MARKERS = (
    "error code:",
    "<html",
    "404: not found",
    "the page you're looking for",
)
HTTP_TIMEOUT = 45
OUT_DIR = os.path.dirname(os.path.abspath(__file__))

SOURCES = (
    ("sc", "https://shareclash.github.io/uploads/{ym}/{i}-{day}.yaml", 5),
    ("cg", "https://clashgithub.github.io/uploads/{ym}/{i}-{day}.txt", 5),
)
# 只认真实代理协议，避免把网页里的 https:// 误当成节点。
NODE_SCHEME = re.compile(
    r"(?:vmess|ssr|ss|trojan|vless|hysteria2|hysteria|tuic|wireguard|anytls)://", re.I
)
# 连续长串才可能是 base64 订阅；短串交给协议白名单处理。
B64_RUN = re.compile(r"[A-Za-z0-9+/=_-]{64,}")


def date_candidates():
    """今天 -> N 天前，倒序返回 (目录 2026/12, 文件名日期 20261205)。"""
    now = datetime.now()
    return [
        (d.strftime("%Y/%m"), d.strftime("%Y%m%d"))
        for d in (now - timedelta(days=n) for n in range(LOOKBACK_DAYS))
    ]


def looks_like_garbage(text):
    head = text[:4096].lower()
    return any(marker in head for marker in BAD_MARKERS)


def decode_bytes(raw):
    """依次尝试 utf-8 / gbk，最后用 replace 兜底，永不抛异常。"""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), "utf-8(replace)"


def count_node_links(text):
    """统计节点链接数，兼容明文（cg0）与 base64 打包（cg1..cg4）两种格式。"""
    found = len(NODE_SCHEME.findall(text))
    if found:
        return found
    for run in B64_RUN.findall(text):
        chunk = run.replace("-", "+").replace("_", "/")
        chunk += "=" * (-len(chunk) % 4)
        try:
            decoded = base64.b64decode(chunk, validate=False)
        except Exception:
            continue
        if len(decoded) > 32:
            found += len(NODE_SCHEME.findall(decoded.decode("utf-8", "replace")))
    return found


def validate(kind, text):
    """返回 (ok, 说明)。不合格的内容不允许覆盖磁盘上的旧文件。"""
    if len(text.encode("utf-8")) < MIN_BYTES:
        return False, f"内容过小（{len(text)} 字符），疑似报错页"
    if looks_like_garbage(text):
        return False, "命中垃圾标记（error code / 404 / html）"

    if kind == "sc":
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            return False, f"YAML 解析失败：{exc}"
        if not isinstance(data, dict):
            return False, "YAML 顶层不是映射"
        proxies = data.get("proxies") or data.get("proxy-providers")
        if not proxies:
            return False, "YAML 中无 proxies / proxy-providers"
        count = len(proxies) if hasattr(proxies, "__len__") else 0
        if count < MIN_NODES:
            return False, "节点数为 0"
        return True, f"{count} 个节点/条目"

    links = count_node_links(text)
    if links < MIN_NODES:
        return False, f"未解析到节点链接（{len(text)} 字符）"
    return True, f"{links} 个节点链接"


def fetch(url):
    """成功返回 (raw, text, enc)，失败返回 (None, None, 原因)。"""
    try:
        resp = requests.get(
            url,
            timeout=HTTP_TIMEOUT,
            verify=False,
            headers={"User-Agent": "Mozilla/5.0 (Super-Node-Getter)"},
        )
    except requests.RequestException as exc:
        return None, None, f"请求异常 {type(exc).__name__}"
    if resp.status_code != 200:
        return None, None, f"HTTP {resp.status_code}"
    if not resp.content:
        return None, None, "响应体为空"
    raw = resp.content
    text, enc = decode_bytes(raw)
    if looks_like_garbage(text):
        return None, None, f"垃圾页（{enc} 解码后命中报错标记）"
    return raw, text, enc


def write_output(kind, index, raw, text):
    """sc 规范化为 UTF-8 YAML；cg 原样写字节，保留上游内容。"""
    if kind == "sc":
        path = os.path.join(OUT_DIR, f"sc{index}.yaml")
        data = yaml.safe_load(text)
        with open(path, "w", encoding="utf-8") as fh:
            yaml.dump(data, fh, allow_unicode=True)
    else:
        path = os.path.join(OUT_DIR, f"cg{index}.txt")
        with open(path, "wb") as fh:
            fh.write(raw)
    return path


def gets():
    dates = date_candidates()
    results = []
    failures = []

    for kind, pattern, count in SOURCES:
        for index in range(count):
            target = None
            tried = []
            for ym, day in dates:
                url = pattern.format(ym=ym, i=index, day=day)
                raw, text, info = fetch(url)
                if text is None:
                    tried.append(f"{day} {info}")
                    continue
                ok, reason = validate(kind, text)
                if not ok:
                    tried.append(f"{day} 校验未通过（{reason}）")
                    continue
                target = (url, raw, text, day, reason, info)
                break

            if target is None:
                failures.append((f"{kind}{index}", tried[-1] if tried else "无候选日期"))
                continue

            url, raw, text, day, reason, enc = target
            path = write_output(kind, index, raw, text)
            name = os.path.basename(path)
            size = os.path.getsize(path)
            results.append(f"{name}: {day} / {size} bytes / {reason} / {enc}")
            print(f"[OK] {name} <- {url} ({size} bytes, {reason}, {enc})")
            if tried:
                print(f"     跳过: {'; '.join(tried[:4])}")

    print("\n=== 汇总 ===")
    print(f"更新成功 {len(results)} 个文件")
    for line in results:
        print("  " + line)
    if failures:
        print(f"本次未更新 {len(failures)} 个文件（保留仓库内旧版本，不写入垃圾）：")
        for name, why in failures:
            print(f"  {name}: {why}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write("### Node update\n")
                for line in results:
                    fh.write(f"- PASS {line}\n")
                for name, why in failures:
                    fh.write(f"- SKIP {name}: 未更新（{why}）\n")
        except OSError:
            pass

    # 上游偶发断更时不返回非零，避免每日任务被标红；
    # 问题由上面的日志与 step summary 反映。
    return 0


if __name__ == "__main__":
    sys.exit(gets())
