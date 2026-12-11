# -*- coding: utf-8 -*-
"""
实现搜书吧论坛登入和发布空间动态

搜书吧的主域名（www.soushu2035.com）是一个多级 meta refresh 跳转迷宫，
最终跳转到每天轮换的真实 Discuz 站点。真实站点的链接有时会先指向一个
"stub" 域名（任何路径都返回 meta refresh 跳转页），因此拿到链接后必须
验证目标站点确实是可以登录的 Discuz 站点，否则继续沿着跳转走下去。
"""
import os
import re
import sys
import time
import logging
import urllib3
from copy import copy
from urllib.parse import urlparse

import requests
import xml.etree.ElementTree as ET

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

ch = logging.StreamHandler(stream=sys.stdout)
ch.setLevel(logging.INFO)
ch.setFormatter(formatter)
logger.addHandler(ch)

REQUEST_TIMEOUT = (10, 20)  # (connect, read) seconds
MAX_WALK_HOPS = 15
MAX_SITE_ATTEMPTS = 3
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = 3  # seconds base
POST_DELAY = 60  # 发帖间隔秒数（站点要求两次发布间隔约 60 秒）
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def http_request(session: requests.Session, method: str, url: str,
                 retries: int = RETRY_ATTEMPTS, **kwargs):
    """带超时和退避重试的请求封装，站点经常断连。"""
    for attempt in range(retries):
        try:
            return session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == retries - 1:
                raise
            logger.warning(f"{method} {url} failed (attempt {attempt + 1}): {e}, retrying")
            time.sleep(RETRY_BACKOFF * (attempt + 1))


def new_session():
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    session.verify = False
    return session


def decode(html_bytes: bytes, content_type: str = "") -> str:
    """自动识别 UTF-8 声明，否则默认按 GBK 解码（Discuz 页面多为 GBK，维护页多为 UTF-8）。"""
    head = html_bytes[:1024].decode("ascii", errors="ignore")
    if re.search(r'charset\s*=\s*["\']?utf-?8', f"{content_type}\n{head}", re.I):
        return html_bytes.decode("utf-8", errors="replace")
    try:
        return html_bytes.decode("gbk", errors="replace")
    except Exception:
        return html_bytes.decode("utf-8", errors="replace")


def extract_title(html: str) -> str:
    """提取页面 <title> 文本，用于日志排查。"""
    m = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
    if not m:
        return ""
    return re.sub(r'\s+', ' ', m.group(1)).strip()


def extract_formhash(html: str):
    """从页面中提取 Discuz formhash，支持多种 HTML 写法。"""
    patterns = [
        r'<input[^>]*name="formhash"[^>]*value="([a-f0-9]+)"',
        r'<input[^>]*value="([a-f0-9]+)"[^>]*name="formhash"',
        r'name=["\']?formhash["\']?\s+value=["\']?([a-f0-9]+)',
    ]
    for pat in patterns:
        m = re.search(pat, html, re.I)
        if m:
            return m.group(1)
    return None


def extract_loginhash(html: str):
    m = re.search(r'<div id="main_messaqge_(.+?)">', html)
    return m.group(1) if m else None


def is_discuz_page(html: str) -> bool:
    """判断页面是否为可登录的 Discuz 站点（含有登录表单）。"""
    return bool(re.search(r'member\.php\?mod=logging|name="formhash"', html))


def walk_for_site(session: requests.Session, start_url: str, max_hops: int = MAX_WALK_HOPS):
    """沿 meta refresh / "搜书吧" 链接走跳转迷宫，返回候选站点的 base URL。

    迷宫页上出现 "搜书吧" 链接即说明找到了候选站点，返回其归一化 URL；
    真正的可用性由 find_site 验证（stub 域名也会给出链接，但无法登录）。
    """
    url = start_url
    visited = set()
    for _ in range(max_hops):
        try:
            resp = http_request(session, "GET", url)
        except Exception as e:
            logger.warning(f"walk request failed: {url} ({e})")
            return None
        html = decode(resp.content, resp.headers.get("Content-Type", ""))
        logger.debug(f"walk {resp.status_code} len={len(html)} {url}")

        link_href = None
        link_m = re.search(r'<a[^>]+href="([^"]+)"[^>]*>\s*搜书吧\s*</a>', html)
        if link_m:
            link_href = link_m.group(1)
        else:
            for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"', html):
                link_href = m.group(1)
                break

        if link_href and is_https_base(link_href):
            logger.info(f"found candidate site link: {link_href}")
            return normalize_base(link_href)

        refresh = re.search(r'url=([^"\']+)', html, re.I)
        if not refresh:
            title = extract_title(html)
            title_info = f" title={title!r}" if title else ""
            logger.warning(f"no link/refresh found at {url} (status={resp.status_code}{title_info})")
            if "维护" in title or "系统维护中" in html:
                logger.warning("site appears to be under maintenance")
            return None
        target = refresh.group(1)
        next_url = target if target.startswith('http') else urljoin_base(url, target)
        if next_url in visited:
            logger.warning(f"walk loop detected at {next_url}")
            return None
        visited.add(next_url)
        url = next_url
    logger.warning("walk exceeded max hops")
    return None


def urljoin_base(base_url: str, path: str) -> str:
    parsed = urlparse(base_url)
    if path.startswith('/'):
        return f"{parsed.scheme}://{parsed.netloc}{path}"
    return base_url


def normalize_base(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/"


def is_https_base(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def find_site(session: requests.Session, hostname: str) -> str:
    """走迷宫拿到候选站点并验证其可登录；每次尝试的 sigin 随机，结果可能不同，
    stub 域名（返回 meta refresh 的假站点）验证失败后重新走迷宫重试。"""
    start = f"http://{hostname}"
    for attempt in range(1, MAX_SITE_ATTEMPTS + 1):
        site = walk_for_site(session, start)
        if not site:
            logger.warning(f"site walk attempt {attempt} failed")
            continue
        try:
            login_page = http_request(session, "GET",
                                      f"{site}member.php?mod=logging&action=login")
            html = decode(login_page.content)
            if extract_formhash(html) and is_discuz_page(html):
                logger.info(f"verified site: {site}")
                return site
            logger.warning(f"site {site} not a loginable Discuz instance (stub?), attempt {attempt}")
        except Exception as e:
            logger.warning(f"site verify failed {site}: {e}, attempt {attempt}")
    return None


class SouShuBaClient:

    def __init__(self, hostname: str, username: str, password: str, questionid: str = '0',
                 answer: str = None, proxies: dict | None = None):
        self.session: requests.Session = new_session()
        self.hostname = hostname
        self.username = username
        self.password = password
        self.questionid = questionid
        self.answer = answer
        self._common_headers = {
            "Host": f"{hostname}",
            "Connection": "keep-alive",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
            "User-Agent": USER_AGENT,
            "Accept-Language": "zh-CN,cn;q=0.9",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        self.proxies = proxies

    def _get(self, url: str):
        return http_request(self.session, "GET", url, proxies=self.proxies)

    def _post(self, url: str, data, headers=None):
        return http_request(self.session, "POST", url, proxies=self.proxies,
                            data=data, headers=headers)

    def login_form_hash(self):
        rst = self._get(f'https://{self.hostname}/member.php?mod=logging&action=login')
        html = decode(rst.content)
        loginhash = extract_loginhash(html)
        formhash = extract_formhash(html)
        if not loginhash or not formhash:
            logger.error(f"login page parse failed: {html[:300]!r}")
            raise RuntimeError("cannot parse login page")
        return loginhash, formhash

    def login(self):
        """Login with username and password"""
        loginhash, formhash = self.login_form_hash()
        login_url = f'https://{self.hostname}/member.php?mod=logging&action=login&loginsubmit=yes' \
                    f'&handlekey=register&loginhash={loginhash}&inajax=1'

        headers = copy(self._common_headers)
        headers["origin"] = f'https://{self.hostname}'
        headers["referer"] = f'https://{self.hostname}/'
        headers["X-Requested-With"] = "XMLHttpRequest"
        payload = {
            'formhash': formhash,
            'referer': f'https://{self.hostname}/',
            'username': self.username,
            'password': self.password,
            'questionid': self.questionid,
            'answer': self.answer or '',
        }

        resp = self._post(login_url, payload, headers)
        ok = any('auth' in c.name for c in self.session.cookies)
        if resp.status_code == 200 and (ok or '欢迎' in decode(resp.content)):
            logger.info(f'Welcome {self.username}!')
        else:
            logger.error(f"login response: {decode(resp.content)[:300]!r}")
            raise ValueError('Verify Failed! Check your username and password!')

    def credit(self):
        try:
            credit_url = f"https://{self.hostname}/home.php?mod=spacecp&ac=credit&showcredit=1&inajax=1&ajaxtarget=extcreditmenu_menu"
            credit_rst = self._get(credit_url)
            credit_html = decode(credit_rst.content)

            match = re.search(r'银币.*?<span id="hcredit_2">(\d+)</span>', credit_html)
            if match:
                return match.group(1)

            try:
                root = ET.fromstring(credit_html)
                cdata_content = root.text
                if cdata_content:
                    m = re.search(r'<span id="hcredit_2">(\d+)</span>', cdata_content)
                    if m:
                        return m.group(1)
            except Exception:
                pass

            full_url = f"https://{self.hostname}/home.php?mod=spacecp&ac=credit"
            full_rst = self._get(full_url)
            full_html = decode(full_rst.content)
            match = re.search(r'银币.*?<span id="hcredit_2">(\d+)</span>', full_html)
            if match:
                return match.group(1)

            logger.warning(f"AJAX response (first 300 chars): {credit_html[:300]!r}")
            logger.warning(f"Full page response (first 300 chars): {full_html[:300]!r}")
            return "unknown"
        except Exception as e:
            logger.warning(f"Failed to get credit: {e}")
            return "unknown"

    def space_form_hash(self):
        rst = self._get(f'https://{self.hostname}/home.php')
        html = decode(rst.content)
        formhash = extract_formhash(html)
        if not formhash:
            logger.error(f"home.php formhash not found: {html[:300]!r}")
            raise RuntimeError("cannot parse home.php formhash")
        return formhash

    def space(self, delay: int = 60, max_posts: int = 5):
        formhash = self.space_form_hash()
        space_url = f"https://{self.hostname}/home.php?mod=spacecp&ac=doing&handlekey=doing&inajax=1"

        headers = copy(self._common_headers)
        headers["origin"] = f'https://{self.hostname}'
        headers["referer"] = f'https://{self.hostname}/home.php'
        headers["X-Requested-With"] = "XMLHttpRequest"

        posts_done = 0
        attempts = 0
        while posts_done < max_posts and attempts < max_posts * 3:
            attempts += 1
            payload = {
                "message": "开心赚银币 {0} 次".format(posts_done + 1).encode("GBK"),
                "addsubmit": "true",
                "spacenote": "true",
                "referer": "home.php",
                "formhash": formhash,
            }
            resp = self._post(space_url, payload, headers)
            text = decode(resp.content)
            if re.search("操作成功", text):
                posts_done += 1
                logger.info(f'{self.username} post {posts_done}nd successfully!')
                if delay > 0:
                    time.sleep(delay)
            else:
                wait = re.search(r'请等待 (\d+) 秒', text)
                if wait:
                    wait_s = int(wait.group(1)) + 2
                    logger.info(f'rate limited, waiting {wait_s}s before retry')
                    time.sleep(wait_s)
                    continue
                logger.warning(f'{self.username} post {posts_done + 1}nd failed (daily limit reached): '
                               f'{text[:200]!r}')
                break


if __name__ == '__main__':
    try:
        hostname = os.environ.get('SOUSHUBA_HOSTNAME', 'www.soushu2035.com')
        username = os.environ.get('SOUSHUBA_USERNAME', '')
        password = os.environ.get('SOUSHUBA_PASSWORD', '')
        if not username or not password:
            logger.error("SOUSHUBA_USERNAME / SOUSHUBA_PASSWORD not set")
            sys.exit(1)

        session = new_session()
        site = find_site(session, hostname)
        if not site:
            logger.error("cannot find a loginable site after multiple attempts")
            sys.exit(1)
        site_url = site.rstrip('/')

        client = SouShuBaClient(urlparse(site_url).hostname, username, password)
        client.login()
        client.space(delay=POST_DELAY)
        credit = client.credit()
        logger.info(f'{client.username} have {credit} coins!')
        logger.info('Qiandao completed successfully!')
    except Exception as e:
        logger.exception(e)
        sys.exit(1)
