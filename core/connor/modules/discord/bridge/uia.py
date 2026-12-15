"""Minimal UI Automation layer.

`Node` is a plain snapshot of one accessibility element (role, name,
automation id, class) plus a few actions. The real implementation builds the
whole subtree with ONE cached UIA request (fast: a single cross-process call)
and keeps the live element behind each node for Invoke / SetFocus / Value.
Tests build `Node` trees by hand (see tests/discord_bridge/fakes.py).

All real UIA calls must happen on the bridge worker thread (COM STA).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Iterator

log = logging.getLogger(__name__)

# UIA control type id -> short role
ROLES = {
    50000: "button", 50002: "checkbox", 50003: "combobox", 50004: "edit", 50005: "link",
    50006: "image", 50007: "listitem", 50008: "list", 50009: "menu", 50010: "menubar", 50011: "menuitem", 50018: "tab",
    50019: "tabitem", 50020: "text", 50024: "treeitem", 50023: "tree", 50025: "custom",
    50026: "group", 50027: "thumb", 50030: "document", 50032: "window", 50033: "pane",
    50034: "header", 50036: "table",
}


@dataclass(eq=False)
class Node:
    role: str = "group"
    name: str = ""
    aid: str = ""
    cls: str = ""
    children: list["Node"] = field(default_factory=list)
    parent: "Node | None" = field(default=None, repr=False)
    # cached Value (ValuePattern, else LegacyIAccessible value) at snapshot time.
    # Chromium puts a link's href here; for edits it's the text (use value() for live).
    val: str = ""

    # ---- actions (overridden by the live implementation / fakes)
    def invoke(self) -> bool:
        return False

    def scroll_down(self) -> bool:
        """Scroll this (scrollable) element one page down. False if not scrollable/at end."""
        return False

    def scroll_into_view(self) -> bool:
        return False

    def scroll_info(self) -> tuple[float, float] | None:
        """(vertical scroll %, viewport size %) of a scrollable element, else None."""
        return None

    def set_scroll(self, percent: float) -> bool:
        """Jump to a vertical scroll percentage (0-100)."""
        return False

    def resnapshot(self) -> "Node | None":
        """Fresh snapshot of just this element's subtree (live only; None = take a full one)."""
        return None

    def focus(self) -> bool:
        return False

    def value(self) -> str | None:
        return None

    def has_focus(self) -> bool:
        return False

    def rect(self) -> tuple[int, int, int, int] | None:
        """Screen bounding box (left, top, right, bottom)."""
        return None

    # ---- traversal
    def walk(self) -> Iterator["Node"]:
        stack = [self]
        while stack:
            n = stack.pop()
            yield n
            stack.extend(reversed(n.children))

    def find(self, pred: Callable[["Node"], bool]) -> "Node | None":
        for n in self.walk():
            try:
                if pred(n):
                    return n
            except Exception:
                continue
        return None

    def find_all(self, pred: Callable[["Node"], bool]) -> list["Node"]:
        out = []
        for n in self.walk():
            try:
                if pred(n):
                    out.append(n)
            except Exception:
                continue
        return out

    def by_aid(self, aid: str) -> "Node | None":
        return self.find(lambda n: n.aid == aid)

    def texts(self) -> list[str]:
        """Leaf text in document order (text nodes + named childless images, e.g. emoji)."""
        out = []
        for n in self.walk():
            if n.role == "text" and n.name:
                out.append(n.name)
            elif n.role == "image" and n.name and not n.children:
                out.append(n.name)
        return out

    def has_cls(self, prefix: str) -> bool:
        return any(tok.startswith(prefix) for tok in self.cls.split())

    def link_parents(self) -> "Node":
        for n in self.walk():
            for c in n.children:
                c.parent = n
        return self


# --------------------------------------------------------------------------- live UIA
class _Uia:
    """Lazily created per worker thread."""

    def __init__(self):
        import comtypes
        import comtypes.client
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as U
        self.U = U
        self.uia = comtypes.client.CreateObject(U.CUIAutomation, interface=U.IUIAutomation)
        cr = self.uia.CreateCacheRequest()
        for pid in (U.UIA_NamePropertyId, U.UIA_ControlTypePropertyId, U.UIA_AutomationIdPropertyId,
                    U.UIA_ClassNamePropertyId, U.UIA_ValueValuePropertyId,
                    U.UIA_LegacyIAccessibleValuePropertyId):
            cr.AddProperty(pid)
        cr.TreeScope = U.TreeScope_Subtree
        cr.TreeFilter = self.uia.RawViewCondition
        self.cache = cr


class LiveNode(Node):
    _el = None
    _u: _Uia | None = None

    def _pattern(self, pid, iface):
        try:
            p = self._el.GetCurrentPattern(pid)
            return p.QueryInterface(iface) if p else None
        except Exception:
            return None

    def invoke(self) -> bool:
        U = self._u.U
        p = self._pattern(U.UIA_InvokePatternId, U.IUIAutomationInvokePattern)
        try:
            if p:
                p.Invoke()
                return True
            p = self._pattern(U.UIA_LegacyIAccessiblePatternId, U.IUIAutomationLegacyIAccessiblePattern)
            if p:
                p.DoDefaultAction()
                return True
            p = self._pattern(U.UIA_SelectionItemPatternId, U.IUIAutomationSelectionItemPattern)
            if p:
                p.Select()
                return True
        except Exception as e:
            log.debug("invoke failed: %s", e)
        return False

    def focus(self) -> bool:
        try:
            self._el.SetFocus()
            return True
        except Exception as e:
            log.debug("SetFocus failed: %s", e)
            return False

    def value(self) -> str | None:
        U = self._u.U
        p = self._pattern(U.UIA_ValuePatternId, U.IUIAutomationValuePattern)
        try:
            return p.CurrentValue if p else None
        except Exception:
            return None

    def has_focus(self) -> bool:
        try:
            return bool(self._el.CurrentHasKeyboardFocus)
        except Exception:
            return False

    def scroll_down(self) -> bool:
        U = self._u.U
        p = self._pattern(U.UIA_ScrollPatternId, U.IUIAutomationScrollPattern)
        try:
            if not p or not p.CurrentVerticallyScrollable:
                return False
            before = p.CurrentVerticalScrollPercent
            if before >= 99.9:
                return False
            p.Scroll(2, 3)                    # ScrollAmount_NoAmount, ScrollAmount_LargeIncrement
            return True
        except Exception as e:
            log.debug("scroll failed: %s", e)
            return False

    def scroll_info(self):
        U = self._u.U
        p = self._pattern(U.UIA_ScrollPatternId, U.IUIAutomationScrollPattern)
        try:
            if p and p.CurrentVerticallyScrollable:
                return float(p.CurrentVerticalScrollPercent), float(p.CurrentVerticalViewSize)
        except Exception as e:
            log.debug("scroll_info failed: %s", e)
        return None

    def set_scroll(self, percent: float) -> bool:
        U = self._u.U
        p = self._pattern(U.UIA_ScrollPatternId, U.IUIAutomationScrollPattern)
        try:
            if p:
                p.SetScrollPercent(-1.0, max(0.0, min(100.0, float(percent))))   # -1 = UIA_ScrollPatternNoScroll
                return True
        except Exception as e:
            log.debug("SetScrollPercent failed: %s", e)
        return False

    def resnapshot(self):
        r = build_tree(self._u, self._el)
        if r is not None:
            r.parent = self.parent
        return r

    def scroll_into_view(self) -> bool:
        U = self._u.U
        p = self._pattern(U.UIA_ScrollItemPatternId, U.IUIAutomationScrollItemPattern)
        try:
            if p:
                p.ScrollIntoView()
                return True
        except Exception as e:
            log.debug("ScrollIntoView failed: %s", e)
        return False

    def rect(self):
        try:
            r = self._el.CurrentBoundingRectangle
            return (r.left, r.top, r.right, r.bottom) if r.right > r.left and r.bottom > r.top else None
        except Exception:
            return None


class LiveTree:
    """Builds `LiveNode` snapshots of a window. One instance per worker thread."""

    def __init__(self):
        self._u = _Uia()

    def snapshot(self, hwnd: int, max_nodes: int = 20000) -> Node | None:
        u = self._u
        try:
            root_el = u.uia.ElementFromHandle(hwnd)
        except Exception as e:
            log.debug("UIA snapshot failed: %s", e)
            return None
        return build_tree(u, root_el, max_nodes)


def build_tree(u: _Uia, element, max_nodes: int = 20000) -> Node | None:
    """One cached UIA request for `element`'s subtree -> LiveNode tree."""
    try:
        el = element.BuildUpdatedCache(u.cache)
    except Exception as e:
        log.debug("UIA snapshot failed: %s", e)
        return None
    count = 0
    U = u.U

    def cached_str(e, pid) -> str:
        try:
            v = e.GetCachedPropertyValue(pid)
        except Exception:
            return ""
        return v if isinstance(v, str) else ""     # "not supported" sentinel is a COM object

    def mk(e) -> LiveNode:
        nonlocal count
        count += 1
        n = LiveNode(role=ROLES.get(e.CachedControlType, "other"), name=e.CachedName or "",
                     aid=e.CachedAutomationId or "", cls=e.CachedClassName or "")
        if n.role in ("link", "image", "group", "custom", "other", "button", "listitem"):
            n.val = (cached_str(e, U.UIA_ValueValuePropertyId)
                     or cached_str(e, U.UIA_LegacyIAccessibleValuePropertyId))
        n._el, n._u = e, u
        return n

    root = mk(el)
    stack = [(el, root)]
    while stack and count < max_nodes:
        e, n = stack.pop()
        try:
            kids = e.GetCachedChildren()
        except Exception:
            kids = None
        if not kids:
            continue
        for i in range(kids.Length):
            ce = kids.GetElement(i)
            try:
                cn = mk(ce)
            except Exception:
                continue
            cn.parent = n
            n.children.append(cn)
            stack.append((ce, cn))
    return root
