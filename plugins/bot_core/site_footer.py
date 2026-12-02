"""Owner-configured public filing links shared by both web pages."""

from html import escape
import re

FOOTER_MARKER = "<!-- PUBLIC_FILING_LINKS -->"
POLICE_FILING_PATTERN = re.compile(r".{1,20}公网安备([0-9]{14})号")


def filing_text(value: str) -> str:
    text = value.strip()
    if text == "-":
        return ""
    if len(text) > 80 or any(ord(char) < 32 or char in "<>" for char in text):
        raise ValueError("备案文字限 80 字，不允许 HTML 或控制字符；使用 - 清空。")
    return text


def police_filing_text(value: str) -> str:
    text = filing_text(value)
    if text and not POLICE_FILING_PATTERN.fullmatch(text):
        raise ValueError("公安备案文字应包含地区、公安备案标识、14 位数字及号，例如：示例公网安备00000000000000号。")
    return text


def render_filing_links(config: object) -> str:
    links = []
    icp = getattr(config, "web_footer_icp", "")
    police = getattr(config, "web_footer_police", "")
    if icp:
        links.append(
            '<a href="https://beian.miit.gov.cn/" target="_blank" '
            f'rel="noopener noreferrer">{escape(icp)}</a>'
        )
    if police:
        match = POLICE_FILING_PATTERN.fullmatch(police)
        if match:
            links.append(
                '<a href="https://beian.mps.gov.cn/#/query/webSearch?code='
                f'{match.group(1)}" target="_blank" rel="noopener noreferrer">'
                '<img class="site-footer__filing-icon" src="/gongan.png" '
                f'width="18" height="18" alt="">{escape(police)}</a>'
            )
    return " ".join(links)
