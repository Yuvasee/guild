import html
import json
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from html.parser import HTMLParser
from importlib.resources import files
from typing import cast

NAV_ID = "bridge-doc-nav"
VIEW_ID = "bridge-doc-view"
DOC_STYLE_ID = "bridge-doc-style"
TERMS_FLAG = "data-viewer-terms"
MIN_HEADINGS = 2
NAV_MAX_BYTES = 2_000_000
_HEAD_END_RE = re.compile(r"</head\s*>", re.I)
ADDED = "data-bridge-added"
"""Marks every element bridge adds to a page, served or live, so a saved copy loses exactly those."""
TERMS_ADDED = "data-bridge-terms"
"""Beside the terms flag when bridge, not the doc, set it."""
ROOT_RECORD = "data-bridge-root"
"""The <html> class, style and data-theme as the page had them, before the shared style and the contents bar."""
BEHIND_BANNER_STYLE = (
    "font:14px system-ui,sans-serif;padding:8px 12px;background:#fff3cd;color:#5c4400;border-radius:0 0 10px 10px"
)
_THEME_SCRIPT_RE = re.compile(rf'<script {ADDED}="theme">window\.bridgeTheme="[a-z]*";</script>'.encode())
_LEGACY_THEME_RE = re.compile(r'window\.bridgeTheme="[a-z]*";')
_LEGACY_SCRIPT_RE = re.compile(
    r"\s*(?:(?P<style>/\* Shared doc style:)"
    rf"|(?P<viewer>document\.documentElement\.setAttribute\('{TERMS_FLAG}',''\);))"
)
"""How each unmarked script bridge added before it marked its parts began, in every version it shipped."""
_PARTS = {
    "bar": "the contents bar",
    "viewer": "the viewer",
    "style": "the shared doc style",
    "theme": "the theme choice",
    "switch": "the theme switch",
    "popover": "the term popover",
    "highlighter": "the code highlighter",
    "fields": "the Fields buttons",
    "behind": "the behind-the-PR line",
    "pr": "the PR line",
    "pinpoint": "the pinpoint widget",
    "zoom": "the diagram zoom",
    "times": "the created and updated line",
    "download": "the download link",
    "star": "the star",
    "icon": "the tab icon",
}
"""What each value of the mark names."""
_LEGACY_IDS = {NAV_ID: "bar", VIEW_ID: "viewer", DOC_STYLE_ID: "style", "ds-theme": "switch", "bdv-pop": "popover"}
"""Parts bridge added before it marked them, known by an id only bridge uses."""
_ATTR_RE = re.compile(r"""\s+([^\s=>/"']+)(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>"']+))?""")
_SCRIPT_CLASSES = frozenset({"bdv-in2", "bdv-in3", "ds-center"})
_LEGACY_ROOT_STYLE = ("padding-left", "padding-top", "box-sizing", "--ds-sticky-top")
_INERT_TAGS = ("template", "textarea")
_RAW_TAGS = ("script", "style")

_STYLE = """
#bridge-doc-nav,#bridge-doc-nav *{all:revert;box-sizing:border-box}
#bridge-doc-nav{--bdn-bg:Canvas;--bdn-fg:CanvasText;--bdn-acc:var(--bdv-link,#2a5db0);color-scheme:light dark;
display:block;position:sticky;top:0;
z-index:2147483000;margin:0;padding:0;background:var(--bdn-bg);color:var(--bdn-fg);
font:16px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif;
background:color-mix(in srgb,var(--bdn-fg) 5%,var(--bdn-bg))}
#bridge-doc-nav summary{display:flex;gap:10px;align-items:center;padding:8px 12px;cursor:pointer;list-style:none;
user-select:none}
#bridge-doc-nav summary::-webkit-details-marker{display:none}
#bridge-doc-nav .bdn-label{flex:none;font-weight:600;color:var(--bdn-acc);border-radius:999px;padding:4px 12px;
background:color-mix(in srgb,var(--bdn-acc) 10%,transparent)}
#bridge-doc-nav .bdn-label::before{content:"\\2630\\00a0\\00a0"}
#bridge-doc-nav details[open] .bdn-label{background:color-mix(in srgb,var(--bdn-acc) 20%,transparent)}
#bridge-doc-nav .bdn-cur{font-weight:600;overflow:hidden;white-space:nowrap;text-overflow:ellipsis;min-width:0;flex:1}
#bridge-doc-nav ol{list-style:none;margin:0;padding:6px 8px 10px;max-height:min(70vh,560px);overflow:auto}
#bridge-doc-nav:not(.bdn-side) ol{position:absolute;left:8px;right:8px;top:calc(100% + 4px);background:var(--bdn-bg);
border-radius:12px;box-shadow:0 10px 24px rgba(0,0,0,.18)}
#bridge-doc-nav li{margin:0;padding:0}
#bridge-doc-nav a{display:block;padding:5px 10px;border-radius:8px;
color:inherit;text-decoration:none;overflow-wrap:anywhere}
#bridge-doc-nav li.bdn-h2 a{font-weight:600;margin-top:2px}
#bridge-doc-nav li.bdn-h3 a{padding-left:24px;font-size:15px;opacity:.8}
#bridge-doc-nav a:hover{background:color-mix(in srgb,var(--bdn-fg) 8%,transparent)}
#bridge-doc-nav a.bdn-on{color:var(--bdn-acc);opacity:1;font-weight:600;
background:color-mix(in srgb,var(--bdn-acc) 14%,transparent)}
#bridge-doc-nav.bdn-top{position:fixed;top:0;left:0;right:0}
#bridge-doc-nav.bdn-side{position:fixed;top:0;left:0;bottom:0;width:var(--bdn-w,240px);overflow:auto;
padding:14px 8px 24px;
background:color-mix(in srgb,var(--bdn-fg) 4%,var(--bdn-bg))}
#bridge-doc-nav.bdn-side summary{cursor:default;padding:2px 10px 10px}
#bridge-doc-nav.bdn-side details .bdn-label{padding:0;color:inherit;font-size:13px;letter-spacing:.08em;
text-transform:uppercase;background:none;opacity:.75}
#bridge-doc-nav.bdn-side .bdn-label::before,#bridge-doc-nav.bdn-side .bdn-cur{display:none}
#bridge-doc-nav.bdn-side ol{max-height:none;overflow:visible;padding:0}
h2[id],h3[id]{scroll-margin-top:64px}
h1,h2,h3,h4{overflow-wrap:anywhere}
@media print{#bridge-doc-nav{display:none}}
"""

_SCRIPT = """
(function(){
var nav=document.getElementById("bridge-doc-nav");if(!nav)return;
var html=document.documentElement,det=nav.querySelector("details"),cur=nav.querySelector(".bdn-cur");
var links=[].slice.call(nav.querySelectorAll("a[href^='#']"));
var heads=[],SIDE_MIN=880,GAP=24,base=null,own=null;
function clear(c){return !c||c==="transparent"||/rgba\\(.*,\\s*0\\)$/.test(c)}
function paint(){var b=getComputedStyle(document.body),root=getComputedStyle(html);
var bg=b.backgroundColor;nav.style.colorScheme=root.colorScheme||"normal";if(clear(bg))bg=root.backgroundColor;
if(!clear(bg))nav.style.setProperty("--bdn-bg",bg);nav.style.setProperty("--bdn-fg",b.color)}
function contentLeft(){var left=Infinity,els=document.body.querySelectorAll("h1,h2,h3,p,table,pre,ul,ol,figure,svg");
for(var i=0;i<els.length;i++){if(nav.contains(els[i]))continue;var r=els[i].getBoundingClientRect();
if(r.width>0&&r.height>0&&r.left<left)left=r.left}return left===Infinity?0:left}
function unshift(){var s=html.style;if(own){s.paddingLeft=own[0];s.paddingTop=own[1];s.boxSizing=own[2]}}
function layout(){if(base===null){var cs=getComputedStyle(html),s=html.style;
own=[s.paddingLeft,s.paddingTop,s.boxSizing];base=[parseFloat(cs.paddingLeft)||0,parseFloat(cs.paddingTop)||0]}
unshift();
var side=window.innerWidth>=SIDE_MIN;
nav.classList.toggle("bdn-side",side);nav.classList.toggle("bdn-top",!side);det.open=side;
if(side){var free=contentLeft()-GAP,w=Math.max(220,Math.min(280,free));nav.style.setProperty("--bdn-w",w+"px");
if(free<w){html.style.paddingLeft=base[0]+w+GAP+"px";html.style.boxSizing="border-box"}}
else html.style.paddingTop=base[1]+nav.offsetHeight+"px"}
function track(){var on=-1;for(var i=0;i<heads.length;i++){if(heads[i]&&heads[i].getBoundingClientRect().top<=72)on=i}
links.forEach(function(a,i){a.classList.toggle("bdn-on",i===on)});
var h2=on;while(h2>0&&links[h2].parentNode.className!=="bdn-h2")h2--;
cur.textContent=on<0?"":links[h2].textContent}
var queued=false;function soon(){if(!queued){queued=true;setTimeout(function(){queued=false;track()},60)}}
function side(){return nav.classList.contains("bdn-side")}
det.querySelector("summary").addEventListener("click",function(e){if(side())e.preventDefault()});
links.forEach(function(a){a.addEventListener("click",function(){if(!side())det.open=false})});
document.addEventListener("click",function(e){if(!side()&&det.open&&!nav.contains(e.target))det.open=false});
document.addEventListener("keydown",function(e){if(e.key==="Escape"&&!side()&&det.open){det.open=false;
nav.querySelector("summary").focus()}});
function start(){heads=links.map(function(a){return document.getElementById(a.getAttribute("href").slice(1))});
paint();layout();track()}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",start);else start();
window.addEventListener("scroll",soon,{passive:true});
window.addEventListener("resize",function(){layout();soon()});
window.addEventListener("load",function(){paint();layout();track()});
window.addEventListener("beforeprint",unshift);window.addEventListener("afterprint",layout);
var dark=window.matchMedia&&matchMedia("(prefers-color-scheme: dark)");
if(dark&&dark.addEventListener)dark.addEventListener("change",function(){setTimeout(paint,0)});
document.addEventListener("ds-theme",paint);
})();
"""

_LIGHT = (
    "--bdv-link:#2a5db0;--bdv-pop-bg:#ffffff;--bdv-pop-fg:#1d1d1b;--bdv-tint:rgba(110,118,129,.085);--bdv-red:#b3261e;"
    "--bdv-green:#1e7a46;--bdv-blue:#2f5d8a;--bdv-violet:#5b4a9e;--bdv-grey:#5f6368;--bdv-amber:#9a5b00"
)
_DARK = (
    "--bdv-link:#8ab4f8;--bdv-pop-bg:#26282c;--bdv-pop-fg:#ece9e4;--bdv-tint:rgba(110,118,129,.15);--bdv-red:#f2a49e;"
    "--bdv-green:#7dd3a0;--bdv-blue:#a8c4ef;--bdv-violet:#c5b5f5;--bdv-grey:#b0b4b9;--bdv-amber:#f0c27a"
)
# Zero-specificity :where() rules lose to any rule of the doc's own, so older docs that style these keep their look.
_VIEW_STYLE = (
    f":root{{{_LIGHT};--bdv-ind:18px}}"
    f"@media (prefers-color-scheme:dark){{:root:not(.bdv-light){{{_DARK}}}}}:root.bdv-dark{{{_DARK}}}"
    """
@media (max-width:600px){:root{--bdv-ind:10px}}
:where(a:link,a:visited){color:var(--bdv-link);text-decoration-thickness:1px;text-underline-offset:2px}
:where(a:hover){text-decoration-thickness:2px}
:where(h2){font-size:1.5em;line-height:1.25;margin:2.2em 0 .6em}
:where(h3){font-size:1.17em;line-height:1.3;margin:1.6em 0 .5em}
.bdv-in2{margin-left:var(--bdv-ind)}
.bdv-in3{margin-left:calc(2*var(--bdv-ind))}
:where(details:not(#bridge-doc-nav details)>summary){cursor:pointer;list-style:none;font-weight:600}
:where(details:not(#bridge-doc-nav details)>summary)::-webkit-details-marker{display:none}
:where(details:not(#bridge-doc-nav details)>summary)::before{content:"";display:inline-block;width:.42em;height:.42em;
border-right:2px solid currentColor;border-bottom:2px solid currentColor;transform:rotate(-45deg);
margin:0 .65em .12em .1em;transition:transform .15s;opacity:.65}
:where(details[open]:not(#bridge-doc-nav details)>summary)::before{transform:rotate(45deg)}
:where(details.item){padding:.5em .75em;margin:.3em 0;border-radius:10px}
:where(details.item[open],details.item:hover){background:var(--bdv-tint)}
:where(details.item>:not(summary)){margin-left:1.3em}
:where(details.item[open]>summary){margin-bottom:.4em}
:where(details.item>summary){font-weight:400}
:where(details.item>summary b,details.item>summary strong){font-weight:700}
.mark{--c:var(--bdv-grey);display:inline-block;font:600 .72em/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;
padding:0 .55em;border-radius:999px;color:var(--c);background:color-mix(in srgb,var(--c) 13%,transparent);
white-space:nowrap;vertical-align:.1em;letter-spacing:.01em;text-transform:lowercase}
.mark.observed{--c:var(--bdv-red)}.mark.reproduced,.mark.fixed-here{--c:var(--bdv-green)}
.mark.from-code{--c:var(--bdv-blue)}.mark.decided{--c:var(--bdv-violet)}.mark.deferred{--c:var(--bdv-amber)}
.mark.needs-decision{--c:var(--bdv-amber);background:color-mix(in srgb,var(--c) 22%,transparent)}
"""
)

_TERMS_STYLE = """
.term[data-def]{text-decoration:underline dashed;text-decoration-thickness:1px;text-underline-offset:.22em;
text-decoration-color:color-mix(in srgb,currentColor 60%,transparent);cursor:pointer;border-radius:3px}
.term[data-def]:hover,.term[data-def][aria-expanded=true]{text-decoration-color:currentColor;
background:color-mix(in srgb,var(--bdv-link,var(--ds-link)) 12%,transparent)}
.term[data-def]:focus-visible{outline:2px solid var(--bdv-link,var(--ds-link));outline-offset:1px}
#bdv-pop{box-sizing:border-box;position:fixed;z-index:2147483600;
max-width:340px;max-height:calc(100vh - 16px);overflow:auto;
padding:8px 12px;border-radius:8px;
background:var(--bdv-pop-bg,var(--ds-th-solid));color:var(--bdv-pop-fg,var(--ds-fg));
box-shadow:0 6px 20px rgba(0,0,0,.2);font:16px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;text-align:left;
white-space:normal;overflow-wrap:anywhere}
#bdv-pop[hidden]{display:none}
@media print{#bdv-pop{display:none}}
"""

_TERMS_SCRIPT = """
(function(){
var root=document.documentElement,pop=null,owner=null;
function terms(){[].forEach.call(document.querySelectorAll("abbr[title],ins[title]"),function(t){
var d=t.getAttribute("title").trim();if(!d||t.hasAttribute("data-def"))return;
t.setAttribute("data-def",d);t.removeAttribute("title");t.classList.add("term")});
[].forEach.call(document.querySelectorAll(".term[data-def]"),function(t){
if(!t.hasAttribute("tabindex"))t.tabIndex=0;t.setAttribute("role","button");t.setAttribute("aria-expanded","false")})}
function place(){if(!owner)return;var rs=owner.getClientRects(),r=rs.length?rs[0]:owner.getBoundingClientRect();
var vw=root.clientWidth,vh=window.innerHeight;pop.style.maxWidth=Math.min(340,vw-24)+"px";
var w=pop.offsetWidth,h=pop.offsetHeight,x=Math.max(12,Math.min(r.left,vw-w-12)),y=r.bottom+6;
if(y+h>vh-8)y=r.top-h-6>=8?r.top-h-6:Math.max(8,vh-h-8);pop.style.left=x+"px";pop.style.top=y+"px"}
function close(){if(!owner)return;owner.setAttribute("aria-expanded","false");owner.removeAttribute("aria-describedby");
owner=null;pop.hidden=true}
function open(t){if(!pop){pop=document.createElement("div");pop.id="bdv-pop";pop.setAttribute("role","tooltip");
pop.setAttribute("data-bridge-added","popover");
document.body.appendChild(pop)}close();owner=t;pop.textContent=t.getAttribute("data-def");pop.hidden=false;
t.setAttribute("aria-expanded","true");t.setAttribute("aria-describedby","bdv-pop");place()}
function termOf(e){var n=e.target;return n&&n.closest?n.closest(".term[data-def]"):null}
document.addEventListener("click",function(e){
var t=termOf(e);if(t){e.preventDefault();if(t===owner)close();else open(t)}
else if(owner&&!pop.contains(e.target))close()});
document.addEventListener("keydown",function(e){if(e.key==="Escape"&&owner){var o=owner;close();o.focus();return}
var t=termOf(e);if(t&&(e.key==="Enter"||e.key===" ")){e.preventDefault();if(t===owner)close();else open(t)}});
document.addEventListener("scroll",place,{passive:true,capture:true});window.addEventListener("resize",place);
function start(){terms()}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",start);else start();
})();
"""

_VIEW_SCRIPT = """
(function(){
var root=document.documentElement,SKIP=/^(SCRIPT|STYLE|TEMPLATE|NAV|LINK|META)$/;
function clear(c){return !c||c==="transparent"||/rgba\\(.*,\\s*0\\)$/.test(c)}
function theme(){var bg=getComputedStyle(document.body).backgroundColor;
if(clear(bg))bg=getComputedStyle(root).backgroundColor;
var m=clear(bg)?null:bg.match(/[\\d.]+/g),dark=!!m&&(.2126*m[0]+.7152*m[1]+.0722*m[2])<128;
root.classList.toggle("bdv-dark",dark);root.classList.toggle("bdv-light",!dark)}
function indent(){var parents=[];[].forEach.call(document.body.querySelectorAll("h2,h3"),function(h){var p=h.parentNode;
if(parents.indexOf(p)<0&&!h.closest("#bridge-doc-nav,details,table,li"))parents.push(p)});
var picked=[];parents.forEach(function(p){var lvl=0,under=false;[].forEach.call(p.children,function(el){
var t=el.tagName;
if(t==="H1"){lvl=0;under=false}else if(t==="H2"){lvl=2;under=true}else if(t==="H3"){
lvl=3;if(under)picked.push([el,"bdv-in2",p])}
else if(lvl&&!SKIP.test(t)&&el.id!=="bdv-pop")picked.push([el,lvl===3&&under?"bdv-in3":"bdv-in2",p])})});
picked=picked.filter(function(x){return getComputedStyle(x[0]).marginLeft==="0px"});
picked.forEach(function(x){x[0].classList.add(x[1])});
picked.forEach(function(x){var r=x[2].getBoundingClientRect(),cs=getComputedStyle(x[2]);
x.push(r.right-(parseFloat(cs.paddingRight)||0)-(parseFloat(cs.borderRightWidth)||0)+1,x[0].getBoundingClientRect().right)});
picked.forEach(function(x){var el=x[0];
x.push(getComputedStyle(el).overflowX==="visible"&&el.scrollWidth>el.clientWidth+1)});
picked.forEach(function(x){if(x[4]>x[3]||x[5])x[0].classList.remove(x[1])})}
function start(){theme();indent()}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",start);else start();
window.addEventListener("load",theme);
var dark=window.matchMedia&&matchMedia("(prefers-color-scheme: dark)");
if(dark&&dark.addEventListener)dark.addEventListener("change",function(){setTimeout(theme,0)});
document.addEventListener("ds-theme",theme);
})();
"""


@dataclass
class _Heading:
    level: int
    at: int
    anchor: str | None
    words: list[str]


class _DocScanner(HTMLParser):
    """Real h2/h3 elements, ids and insertion points, as a browser would parse them: never inside scripts, styles,
    comments, attribute values or templates."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.headings: list[_Heading] = []
        self.ids: set[str] = set()
        self.title_at: int | None = None
        """Where the first h1 starts, if it comes before any h2 or h3."""
        self.after_body: int | None = None
        self.after_head: int | None = None
        self.after_doctype: int | None = None
        self.html_attrs_at: int | None = None
        self.after_html_tag: int | None = None
        self.after_head_tag: int | None = None
        self.has_icon = False
        self.in_title = False
        self.inert = 0
        self.raw = False
        self.open: _Heading | None = None

    def position(self) -> int:
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        at = self.position()
        anchor = next((value for name, value in attrs if name == "id" and value), None)
        if anchor:
            self.ids.add(anchor)
        # Inside these a tag is only text to a browser.
        is_text = bool(self.inert) or self.in_title
        if tag == "title":
            self.in_title = True
        if tag == "head" and not is_text and self.after_head_tag is None:
            self.after_head_tag = at + len(self.get_starttag_text() or "")
        elif tag == "link" and not is_text:
            self.has_icon |= any("icon" in (value or "").lower().split() for name, value in attrs if name == "rel")
        elif tag == "html" and self.html_attrs_at is None:
            self.after_html_tag = at + len(self.get_starttag_text() or "")
            self.html_attrs_at = -1 if any(name == TERMS_FLAG for name, _ in attrs) else at + len("<html")
        elif tag == "body" and self.after_body is None:
            self.after_body = at + len(self.get_starttag_text() or "")
        elif tag in _INERT_TAGS:
            self.inert += 1
        elif tag in _RAW_TAGS:
            self.raw = True
        elif tag == "h1" and not (self.inert or self.headings or self.open or self.title_at is not None):
            self.title_at = at
        elif tag in ("h2", "h3") and not self.inert and self.open is None:
            self.open = _Heading(int(tag[1]), at, anchor, [])

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if tag in _INERT_TAGS and self.inert:
            self.inert -= 1
        elif tag in _RAW_TAGS:
            self.raw = False
        elif self.open is not None and tag == f"h{self.open.level}":
            self.headings.append(self.open)
            self.open = None
        elif tag == "head" and self.after_head is None:
            end = _HEAD_END_RE.match(self.text, self.position())
            self.after_head = end.end() if end else None

    def handle_data(self, data: str) -> None:
        if self.open is not None and not self.raw:
            self.open.words.append(data)

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype") and self.after_doctype is None:
            self.after_doctype = self.text.index(">", self.position()) + 1


def build_tag(tag: str, attrs: list[tuple[str, str | None]]) -> str:
    return f"<{tag}" + "".join(f" {k}" if v is None else f' {k}="{html.escape(v)}"' for k, v in attrs) + ">"


def _drop_classes(attrs: list[tuple[str, str | None]], drop: Callable[[str], bool]) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for name, value in attrs:
        if name == "class" and value is not None:
            value = " ".join(c for c in value.split() if not drop(c))
            if not value:
                continue
        out.append((name, value))
    return out


class _AddedScanner(HTMLParser):
    """Where a page holds what bridge added, as a browser would parse it: never inside a script, a style, a comment, a
    textarea or a template. Each edit is (start, end, replacement)."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.text = text
        self.line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.edits: list[tuple[int, int, str]] = []
        self.found: list[str] = []
        self.inert = 0
        self._cut: tuple[str, int, int, str] | None = None
        """An element being removed: its tag, where it starts, how deep same-named tags nest in it, what it is."""
        self._root: tuple[list[tuple[str, str | None]], int, int] | None = None
        """The <html> tag, edited once the whole page is read: a legacy viewer found later decides what is ours."""
        self._script: tuple[int, list[str]] | None = None
        self._code: tuple[int, str, list[str], int] | None = None
        """A long code element being undone: start, its start tag rebuilt, its text, nesting."""
        self._unwrap: list[tuple[str, int]] = []
        """Wrappers being unwrapped: tag, nesting of same-named tags."""
        self.legacy_view = False

    def position(self) -> int:
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def _tag_end(self, at: int) -> int:
        return self.text.index(">", at) + 1

    def _note(self, what: str) -> None:
        if what not in self.found:
            self.found.append(what)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, self.position(), closed=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(tag, attrs, self.position(), closed=True)

    def _open(self, tag: str, attrs: list[tuple[str, str | None]], at: int, closed: bool) -> None:
        end = at + len(self.get_starttag_text() or "")
        if self._cut is not None:
            if tag == self._cut[0] and not closed:
                self._cut = (self._cut[0], self._cut[1], self._cut[2] + 1, self._cut[3])
            return
        if self._code is not None:
            if tag == "code" and not closed:
                self._code = (*self._code[:3], self._code[3] + 1)
            return
        if tag in _INERT_TAGS and not closed:
            self.inert += 1
        if self.inert:
            return
        named = dict(attrs)
        own_id = named.get("id") or ""
        what = (
            _PARTS.get(named[ADDED] or "", "what bridge added") if ADDED in named
            else _PARTS[_LEGACY_IDS[own_id]] if tag in ("nav", "style", "div") and own_id in _LEGACY_IDS
            else _PARTS["behind"] if tag == "div" and attrs == [("style", BEHIND_BANNER_STYLE)]
            else None
        )  # fmt: skip
        if tag == "script" and not attrs and what is None:
            self._script = (at, [])
        # A browser saves a void element without the slash, and it has no end tag to cut up to.
        closed = closed or tag == "link"
        if what is not None:
            if own_id == VIEW_ID and ADDED not in named:
                self.legacy_view = True
            self._note(what)
            if closed:
                self.edits.append((at, end, ""))
            else:
                self._cut = (tag, at, 0, what)
            return
        if tag == "html":
            self._root = (attrs, at, end)
            return
        if "data-bridge-wrap" in named and not closed:
            self.edits.append((at, end, ""))
            self._unwrap.append((tag, 0))
            self._note("the scroll boxes")
            return
        if self._unwrap and tag == self._unwrap[-1][0] and not closed:
            self._unwrap[-1] = (tag, self._unwrap[-1][1] + 1)
        classes = (named.get("class") or "").split()
        if tag == "code" and "ds-long" in classes and not closed:
            rebuilt = build_tag(tag, _drop_classes(attrs, lambda c: c == "ds-long"))
            self._code = (at, rebuilt, [], 0)
            self._note("the code line breaks")
            return
        new = attrs
        for mark, what in (("data-ds-widened", "the widened tables"), ("data-ds-turned", "the dark diagram colours")):
            if mark in named:
                own = named[mark] or ""
                new = [(k, v) for k, v in new if k not in (mark, "style")] + ([("style", own)] if own else [])
                self._note(what)
        if any(c in _SCRIPT_CLASSES for c in classes):
            new = _drop_classes(new, lambda c: c in _SCRIPT_CLASSES)
            self._note("the layout classes")
        if new is not attrs:
            self.edits.append((at, end, build_tag(tag, new)))

    def _edit_root(self, attrs: list[tuple[str, str | None]], at: int, end: int) -> None:
        named = dict(attrs)
        record = named.get(ROOT_RECORD)
        legacy_done = "data-ds-done" in named and record is None
        ours = {ROOT_RECORD, "data-ds-done", TERMS_ADDED}
        if TERMS_ADDED in named or self.legacy_view or "data-ds-done" in named:
            ours.add(TERMS_FLAG)
        new = [(k, v) for k, v in attrs if k not in ours]
        if record is not None:
            try:
                loaded: object = json.loads(record)
            except ValueError:
                loaded = {}
            kept = cast("dict[str, object]", loaded) if isinstance(loaded, dict) else {}
            new = [(k, v) for k, v in new if k not in ("class", "style", "data-theme")]
            for key, name in (("c", "class"), ("s", "style"), ("t", "data-theme")):
                if isinstance(value := kept.get(key), str) and value:
                    new.append((name, value))
        elif legacy_done:
            new = _drop_classes(new, lambda c: c.startswith(("ds-", "bdv-")))
            new = [(k, v) for k, v in new if k != "data-theme"]
            new = [(k, _drop_declarations(v, _LEGACY_ROOT_STYLE) if k == "style" else v) for k, v in new]
            new = [(k, v) for k, v in new if not (k == "style" and not v)]
        if new == attrs:
            return
        dropped = {k for k, _ in attrs} - {k for k, _ in new}
        kept_as_is = all((k, v) in attrs for k, v in new)
        # Only dropping marks: the rest of the tag stays as the author wrote it.
        tag_text = self.text[at:end]
        piece = (
            _ATTR_RE.sub(lambda m: "" if m.group(1).lower() in dropped else m.group(0), tag_text)
            if kept_as_is
            else (build_tag("html", new))
        )
        self.edits.append((at, end, piece))
        self.found.insert(0, "the marks on <html>")

    def handle_endtag(self, tag: str) -> None:
        at = self.position()
        if self._cut is not None:
            name, start, depth, what = self._cut
            if tag != name:
                return
            if depth:
                self._cut = (name, start, depth - 1, what)
                return
            end = self._tag_end(at)
            self.edits.append((start, end, ""))
            self._cut = None
            return
        if self._code is not None:
            start, rebuilt, words, depth = self._code
            if tag != "code":
                return
            if depth:
                self._code = (start, rebuilt, words, depth - 1)
                return
            self.edits.append(
                (start, self._tag_end(at), rebuilt + html.escape("".join(words), quote=False) + "</code>")
            )
            self._code = None
            return
        if tag in _INERT_TAGS and self.inert:
            self.inert -= 1
            return
        if tag == "script" and self._script is not None:
            start, words = self._script
            self._script = None
            content = "".join(words)
            if _LEGACY_THEME_RE.fullmatch(content):
                self.edits.append((start, self._tag_end(at), ""))
                self._note("the theme choice")
            elif legacy := _LEGACY_SCRIPT_RE.match(content):
                self.edits.append((start, self._tag_end(at), ""))
                self._note(_PARTS[legacy.lastgroup or "style"])
                self.legacy_view = self.legacy_view or legacy.lastgroup == "viewer"
        if self._unwrap and tag == self._unwrap[-1][0]:
            name, depth = self._unwrap[-1]
            if depth:
                self._unwrap[-1] = (name, depth - 1)
            else:
                self._unwrap.pop()
                self.edits.append((at, self._tag_end(at), ""))

    def close(self) -> None:
        super().close()
        if self._root is not None:
            self._edit_root(*self._root)

    def handle_data(self, data: str) -> None:
        if self._code is not None:
            self._code[2].append(data)
        elif self._script is not None:
            self._script[1].append(data)


def _drop_declarations(style: str | None, names: tuple[str, ...]) -> str | None:
    if style is None:
        return None
    kept = [d.strip() for d in style.split(";") if d.strip() and d.split(":", 1)[0].strip().lower() not in names]
    return "; ".join(kept)


def remove_injected_parts(text: str) -> tuple[str, list[str]]:
    """The page without what bridge added to it, served or live in a browser, and the names of what was there; a page
    with none of it comes back as it was. Only parts bridge marked as its own, or that carry an id only bridge uses, are
    removed, and only where a browser would read them as elements."""
    scanner = _AddedScanner(text)
    try:
        scanner.feed(text)
        scanner.close()
    except (AssertionError, ValueError):
        return text, []
    for start, end, piece in sorted(scanner.edits, key=lambda edit: edit[0], reverse=True):
        text = text[:start] + piece + text[end:]
    return text, scanner.found


def convert_doc_to_viewable(doc: bytes) -> bytes:
    """The doc with the viewer's styles and term popovers, its <html> flagged so the doc's own fallback stays off, and,
    with two or more h2/h3 headings, ids on them and a contents bar built from them; as is when it already carries
    them or is too large to scan on each request."""
    if len(doc) > NAV_MAX_BYTES:
        return doc
    text, _ = remove_injected_parts(doc.decode("utf-8", "surrogateescape"))
    scanner = _DocScanner(text)
    try:
        scanner.feed(text)
        scanner.close()
    except (AssertionError, ValueError):
        return doc
    if VIEW_ID in scanner.ids or NAV_ID in scanner.ids:
        return doc
    edits: list[tuple[int, str]] = []
    if scanner.html_attrs_at is not None and scanner.html_attrs_at >= 0:
        edits.append((scanner.html_attrs_at, f" {TERMS_FLAG} {TERMS_ADDED}"))
    nav = ""
    if len(scanner.headings) >= MIN_HEADINGS:
        taken = set(scanner.ids)
        entries: list[tuple[int, str, str]] = []
        for heading in scanner.headings:
            label = " ".join("".join(heading.words).split())
            anchor = heading.anchor
            if anchor is None:
                anchor = _pick_anchor(label, taken)
                taken.add(anchor)
                edits.append((heading.at + len("<h2"), f' id="{html.escape(anchor)}"'))
            entries.append((heading.level, anchor, label or "(untitled)"))
        nav = _build_nav(entries)
    insert_at = next(
        (at for at in (scanner.after_body, scanner.after_head, scanner.after_doctype) if at is not None), 0
    )
    view = (
        f'<style id="{VIEW_ID}" {ADDED}="viewer">{_VIEW_STYLE}</style>'
        f'<script {ADDED}="viewer">'
        f"(function(r){{if(!r.hasAttribute('{TERMS_FLAG}'))r.setAttribute('{TERMS_ADDED}','');"
        f"r.setAttribute('{TERMS_FLAG}','')}})(document.documentElement);{_VIEW_SCRIPT}</script>"
    )
    style = "" if DOC_STYLE_ID in scanner.ids else build_doc_style()
    edits.append((insert_at, nav + view + style))
    for at, piece in sorted(edits, key=lambda edit: edit[0], reverse=True):
        text = text[:at] + piece + text[at:]
    return text.encode("utf-8", "surrogateescape")


def add_pr_line(page: bytes, url: str, label: str) -> bytes:
    """The page with a link to its PR above its title, in the title's column; without a title, at the top of the
    body."""
    text = page.decode("utf-8", "surrogateescape")
    scanner = _DocScanner(text)
    try:
        scanner.feed(text)
        scanner.close()
    except (AssertionError, ValueError):
        return page
    points = (scanner.title_at, scanner.after_body, scanner.after_head, scanner.after_doctype)
    at = next((at for at in points if at is not None), 0)
    line = (
        f'<div {ADDED}="pr" style="font:600 14px/1.4 system-ui,sans-serif;margin:8px 0;overflow-wrap:anywhere">'
        f'<a href="{html.escape(url)}">{html.escape(label)}</a></div>'
    )
    return (text[:at] + line + text[at:]).encode("utf-8", "surrogateescape")


def find_insert_point_after_body(text: str) -> int | None:
    """Just after the page's own <body> tag; None without one, or when the text cannot be read as HTML. Script text
    and quoted attributes are not mistaken for tags."""
    scanner = _DocScanner(text)
    try:
        scanner.feed(text)
        scanner.close()
    except (AssertionError, ValueError):
        return None
    return scanner.after_body


def convert_page_to_styled(text: str) -> str | None:
    """The page with one copy of the current shared doc style, right after its <body> tag, and nothing else bridge adds
    when serving: a page saved from the browser carries those, and served again it would hold them twice. None when it
    is already so or cannot be read as HTML."""
    bare, _ = remove_injected_parts(text)
    scanner = _DocScanner(bare)
    try:
        scanner.feed(bare)
        scanner.close()
    except (AssertionError, ValueError):
        return None
    if DOC_STYLE_ID in scanner.ids:
        return None
    at = next((at for at in (scanner.after_body, scanner.after_head, scanner.after_doctype) if at is not None), 0)
    styled = bare[:at] + build_doc_style() + bare[at:]
    return None if styled == text else styled


def convert_served_page_to_styled(page: bytes) -> bytes:
    """A page as /p/ serves it: with the current shared doc style, so a style change reaches pages registered before
    it; as is when it is too large to scan or not UTF-8."""
    if len(page) > NAV_MAX_BYTES:
        return page
    try:
        text = page.decode("utf-8")
    except UnicodeDecodeError:
        return page
    styled = convert_page_to_styled(text)
    return page if styled is None else styled.encode("utf-8")


THEMES = ("light", "dark", "auto")


def convert_page_to_themed(page: bytes, theme: str | None) -> bytes:
    """A served doc or page told the reader's theme choice, ahead of the shared style that applies it: a review doc is
    sandboxed and cannot keep the choice in the browser itself."""
    style = f'<style id="{DOC_STYLE_ID}"'.encode()
    if theme not in THEMES or page.find(style) < 0:
        return page
    page = _THEME_SCRIPT_RE.sub(b"", page)
    at = page.find(style)
    return page[:at] + f'<script {ADDED}="theme">window.bridgeTheme="{theme}";</script>'.encode() + page[at:]


def convert_page_to_starrable(page: bytes, url: str, starred: bool) -> bytes:
    """A served page told where its star is saved and whether it is starred, ahead of the shared style that draws the
    star; the address comes from here so the one-file copy, which has the style, holds no address of this server."""
    style = f'<style id="{DOC_STYLE_ID}"'.encode()
    at = page.find(style)
    if at < 0:
        return page
    value = json.dumps({"url": url, "starred": starred}, separators=(",", ":"))
    told = f'<script {ADDED}="star">window.bridgeStar={value};</script>'
    return page[:at] + told.encode() + page[at:]


DASHBOARD_THEME_SCRIPT = b'<script id="theme-first">'


def convert_dashboard_to_themed(page: bytes, theme: str | None) -> bytes:
    """The dashboard told the reader's saved theme ahead of its first script, which applies it before first paint."""
    if theme not in THEMES:
        return page
    told = f'<script {ADDED}="theme">window.bridgeTheme="{theme}";</script>'.encode()
    return page.replace(DASHBOARD_THEME_SCRIPT, told + DASHBOARD_THEME_SCRIPT, 1)


@cache
def build_doc_style() -> str:
    """The shared doc style: colours code by language and gives links, paths, names and evidence words their roles,
    with no borders or lines; its highlighter loads only when the doc has a code block."""
    web = files("bridge").joinpath("web")
    css = web.joinpath("doc-style.css").read_text(encoding="utf-8")
    script = web.joinpath("doc-style.js").read_text(encoding="utf-8")
    return (
        f'<style id="{DOC_STYLE_ID}" {ADDED}="style">{css}{_TERMS_STYLE}</style>'
        f'<script {ADDED}="style">{script}</script><script {ADDED}="style">{_TERMS_SCRIPT}</script>'
    )


@cache
def _build_diagram_zoom() -> bytes:
    script = files("bridge").joinpath("web/diagram-zoom.js").read_text(encoding="utf-8")
    return f'<script {ADDED}="zoom">{script}</script>'.encode()


def _build_icon_url(shapes: str) -> str:
    svg = f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>{shapes}</svg>"
    return "data:image/svg+xml," + urllib.parse.quote(svg, safe=" ='/:.")


PAGE_ICON = _build_icon_url(
    "<rect width='16' height='16' rx='3' fill='#2f6fde'/>"
    "<path d='M4 5h8M4 8h8M4 11h5' stroke='#fff' stroke-width='1.6'/>"
)
DOC_ICON = _build_icon_url(
    "<rect width='16' height='16' rx='3' fill='#1a7f37'/>"
    "<path d='M3.5 8.5l3 3 6-7' stroke='#fff' stroke-width='2.2' fill='none'/>"
)


def convert_page_to_iconed(page: bytes, icon_url: str) -> bytes:
    """The page with a tab icon at the start of its head; as is when it declares its own or cannot be read as HTML."""
    text = page.decode("utf-8", "surrogateescape")
    scanner = _DocScanner(text)
    try:
        # The head is at the start, so a large page is not scanned whole on every request.
        scanner.feed(text[:NAV_MAX_BYTES])
        scanner.close()
    except (AssertionError, ValueError):
        return page
    if scanner.has_icon:
        return page
    # Without a <head> tag the parser still opens one here, before the first element that belongs to it.
    starts = (scanner.after_head_tag, scanner.after_html_tag, scanner.after_doctype)
    # A byte order mark stays first: after anything else it is text, which would end the head.
    at = next((at for at in starts if at is not None), int(text.startswith("\ufeff")))
    link = f'<link {ADDED}="icon" rel="icon" href="{icon_url}">'
    return (text[:at] + link + text[at:]).encode("utf-8", "surrogateescape")


def add_before_body_end(page: bytes, part: bytes) -> bytes:
    """The page with the part just before its last </body>, or at the end."""
    at = page.lower().rfind(b"</body>")
    return page + part if at < 0 else page[:at] + part + page[at:]


def convert_page_to_zoomable(page: bytes) -> bytes:
    """The page with the diagram zoom. Inline, so a <base> cannot send it elsewhere and a sandboxed review doc runs it
    as it runs its own scripts."""
    return add_before_body_end(page, _build_diagram_zoom())


def _pick_anchor(label: str, taken: set[str]) -> str:
    base = re.sub(r"[^\w]+", "-", label.lower()).strip("-")[:60].strip("-") or "section"
    anchor, n = base, 2
    while anchor in taken:
        anchor, n = f"{base}-{n}", n + 1
    return anchor


def _build_nav(entries: list[tuple[int, str, str]]) -> str:
    items = "".join(
        f'<li class="bdn-h{level}"><a href="#{html.escape(anchor)}">{html.escape(label)}</a></li>'
        for level, anchor, label in entries
    )
    return (
        f'<nav id="{NAV_ID}" {ADDED}="bar" aria-label="Contents"><style>{_STYLE}</style>'
        f'<details><summary><span class="bdn-label">Contents</span><span class="bdn-cur"></span></summary>'
        f"<ol>{items}</ol></details>"
        f"<script>{_SCRIPT}</script></nav>"
    )
