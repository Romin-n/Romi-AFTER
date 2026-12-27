# -*- coding: utf-8 -*-
"""Build-time entry optimizer for the AFTER GitHub Pages site.

This runs after _site is unpacked, so the source zip and the 765 web baseline
stay untouched.  It:
  * merges the 17 stylesheet requests into one hashed bundle,
  * merges the 27 startup script requests into one hashed bundle,
  * makes index.html the actual app instead of a 404-byte redirect page,
  * defers the hidden 3.5MB punishment video + hidden 2.1MB punishment image,
  * starts the gate whitelist fetch in parallel with the device check.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile


LINK_RE = re.compile(r'<link\b[^>]*\brel=["\']stylesheet["\'][^>]*>', re.I)
HREF_RE = re.compile(r'\bhref=["\']([^"\']+)["\']', re.I)
SCRIPT_RE = re.compile(r'<script\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*>\s*</script>', re.I)


def read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def sha8(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:10]


def is_local(asset: str) -> bool:
    return not re.match(r"^(?:[a-z]+:)?//", asset, re.I) and not asset.startswith("data:")


def asset_path(root: pathlib.Path, url: str) -> pathlib.Path:
    clean = url.split("?", 1)[0].split("#", 1)[0].lstrip("./")
    return root / clean


def esbuild_minify(kind: str, data: bytes) -> bytes:
    """Minify with esbuild if available; never fail the deploy if the runner lacks it."""
    esbuild = shutil.which("esbuild")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if esbuild:
        cmd = [esbuild]
    elif npx:
        cmd = [npx, "--yes", "esbuild@0.28.2"]
    else:
        print("esbuild/npx not found; keeping unminified %s" % kind, file=sys.stderr)
        return data
    with tempfile.TemporaryDirectory() as td:
        src = pathlib.Path(td) / ("input." + kind)
        dst = pathlib.Path(td) / ("output." + kind)
        src.write_bytes(data)
        cmd = cmd + [str(src)]
        if kind == "js":
            cmd += ["--minify-whitespace", "--minify-syntax"]
        else:
            cmd += ["--minify"]
        cmd += ["--log-level=error", "--outfile=" + str(dst)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode == 0 and dst.is_file() and dst.stat().st_size > 0:
                out = dst.read_bytes()
                if kind == "js":
                    # Syntax sanity: keep esbuild's earlier warning (assign-to-const in app code)
                    # out of stdout but do not let it hide a real parse failure.
                    pass
                return out
            print("esbuild minify skipped (%s): %s" % (kind, (r.stderr or "").strip()[:300]), file=sys.stderr)
        except Exception as exc:
            print("esbuild minify skipped (%s): %r" % (kind, exc), file=sys.stderr)
    return data


def patch_access_gate(js: str) -> str:
    """Keep 765 behavior, only stop blocking the first paint on GitHub list I/O."""
    orig = js

    # Give the Cloudflare worker a little more room on slow mobile networks.
    js = js.replace("timeoutMs || 3500", "timeoutMs || 6000")
    js = js.replace(
        'await deviceApi("/check", { token: token, deviceId: dev });',
        'await deviceApi("/check", { token: token, deviceId: dev }, 4500);',
    )

    start_cfg = js.index("  function loadGateConfig() {")
    end_cfg = js.index("  function deviceEnabled() {", start_cfg)
    new_cfg = '''  async function fetchGateConfigFrom(url) {
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    var timer = setTimeout(function () { try { if (ctrl) ctrl.abort(); } catch (e) {} }, 2600);
    try {
      var res = await fetch(url + (url.indexOf("?") >= 0 ? "&" : "?") + "t=" + Date.now(), {
        cache: "no-store",
        signal: ctrl ? ctrl.signal : undefined
      });
      if (!res.ok) return null;
      var data = await res.json();
      return normalizeGateCfg(data);
    } catch (e3) {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  function applyGateConfig(cfg) {
    if (!cfg) return;
    gateCfg = cfg;
    try { store.setItem(GATE_CONFIG_CACHE_KEY, JSON.stringify(cfg)); } catch (e2) {}
  }

  function loadGateConfig() {
    if (gateCfgPromise) return gateCfgPromise;
    var inline = normalizeGateCfg(window.AFTER_GATE_CONFIG || null);
    if (inline) {
      /* 构建时把 gate-config.json 内联进页面：门禁立即出现，不再等 GitHub 网络 */
      gateCfg = inline;
      gateCfgPromise = Promise.resolve(gateCfg);
      Promise.all([fetchGateConfigFrom(GATE_CONFIG_URL), fetchGateConfigFrom(GATE_CONFIG_FALLBACK_URL)]).then(function (results) {
        for (var i = 0; i < results.length; i++) {
          if (results[i]) { applyGateConfig(results[i]); break; }
        }
      }).catch(function () {});
      return gateCfgPromise;
    }
    var cached = readGateCfgCache();
    if (cached) {
      /* 这份网关配置本机已有：立即用缓存放行，后台静默刷新，不再先等 GitHub 两跳 */
      gateCfg = cached;
      gateCfgPromise = Promise.resolve(gateCfg);
      Promise.all([fetchGateConfigFrom(GATE_CONFIG_URL), fetchGateConfigFrom(GATE_CONFIG_FALLBACK_URL)]).then(function (results) {
        for (var i = 0; i < results.length; i++) {
          if (results[i]) { applyGateConfig(results[i]); break; }
        }
      }).catch(function () {});
      return gateCfgPromise;
    }
    gateCfgPromise = new Promise(function (resolve) {
      /* 两个源并行拉，谁先回有效配置立即放行，不再等最慢的一条 */
      var settled = false;
      var left = 2;
      function done(cfg) {
        left -= 1;
        if (!settled && cfg) { settled = true; applyGateConfig(cfg); resolve(gateCfg); }
        else if (!settled && left <= 0) { settled = true; resolve(gateCfg); }
      }
      fetchGateConfigFrom(GATE_CONFIG_URL).then(done, function () { done(null); });
      fetchGateConfigFrom(GATE_CONFIG_FALLBACK_URL).then(done, function () { done(null); });
    });
    return gateCfgPromise;
  }

'''
    js = js[:start_cfg] + new_cfg + js[end_cfg:]

    old_submit = '''    submitEl.disabled = true;
    setMsg("正在验证…");
    var codeValue = String(parseInt(code, 10));
    h = hashPair(qq, codeValue);
    /* 每次提交都强制拉最新线上名单：作者刚恢复被注销的编号后，玩家点一次就能进 */
    try { await refreshList(true); } catch (e) {}
    if (revoked.indexOf(h) >= 0 || bannedQQ(qq)) {
      setMsg("这个编号已被注销。", true);
      if (submitEl) submitEl.disabled = false;
      return;
    }
    if (deviceEnabled()) {
      var accessRes = null;
      try {
        accessRes = await deviceApi("/access", { qq: qq, code: codeValue, deviceId: deviceId() });
      } catch (e) {}
      if (accessRes && accessRes.data) {
        var ad = accessRes.data;
        if (ad.ok && ad.token) {
          passToken(h, qq, ad.token);
          if (creatorLogin) { try { store.setItem(CREATOR_BOUND_KEY, "1"); } catch (e) {} }
          /* passToken 里会清标记；这里需仅对 creator 置回 */
          return;
        }
        if (ad.reason === "bound") {
          setMsg("此编号已绑定其他设备，请联系作者解绑。", true);
          submitEl.disabled = false;
          return;
        }
        if (ad.reason === "revoked") {
          setMsg("这个编号已被注销。", true);
          submitEl.disabled = false;
          return;
        }
        if (ad.reason === "invalid") {
          submitEl.disabled = false;
          if (creatorLogin) setMsg("制作者通道尚未就绪，请稍后再试。", true);
          else failOnce();
          return;
        }
        /* unavailable / server_error：暂时连不上绑定服务时回退旧静态名单，避免把 1500 人锁在门外 */
      }
      if (creatorLogin) {
        submitEl.disabled = false;
        setMsg("制作者通道需要联网验证本机，请检查网络后重试。", true);
        return;
      }
    } else if (creatorLogin) {
      submitEl.disabled = false;
      setMsg("制作者通道需要联网验证本机，请检查网络后重试。", true);
      return;
    }
'''
    new_submit = '''    submitEl.disabled = true;
    setMsg("正在验证…");
    var codeValue = String(parseInt(code, 10));
    h = hashPair(qq, codeValue);
    /* 名单刷新和设备门禁并行：不再先卡在拉 GitHub 名单上 */
    var listRefresh = refreshList(true).catch(function () {});
    if (deviceEnabled()) {
      var accessRes = null;
      try {
        accessRes = await deviceApi("/access", { qq: qq, code: codeValue, deviceId: deviceId() });
      } catch (e) {}
      if (accessRes && accessRes.data) {
        var ad = accessRes.data;
        if (ad.ok && ad.token) {
          passToken(h, qq, ad.token);
          if (creatorLogin) { try { store.setItem(CREATOR_BOUND_KEY, "1"); } catch (e) {} }
          return;
        }
        if (ad.reason === "bound") {
          setMsg("此编号已绑定其他设备，请联系作者解绑。", true);
          submitEl.disabled = false;
          return;
        }
        if (ad.reason === "revoked") {
          setMsg("这个编号已被注销。", true);
          submitEl.disabled = false;
          return;
        }
        if (ad.reason === "invalid") {
          /* Worker 已给出权威的 invalid；最多再等 1.2s 看名单是否刚标成注销 */
          await Promise.race([
            listRefresh,
            new Promise(function (resolve) { setTimeout(resolve, 1200); })
          ]);
          if (revoked.indexOf(h) >= 0 || bannedQQ(qq)) {
            setMsg("这个编号已被注销。", true);
          } else if (creatorLogin) {
            setMsg("制作者通道尚未就绪，请稍后再试。", true);
          } else {
            failOnce();
          }
          submitEl.disabled = false;
          return;
        }
        /* unavailable / server_error：暂时连不上绑定服务时回退旧静态名单，避免把人锁在门外 */
      }
      if (creatorLogin) {
        submitEl.disabled = false;
        setMsg("制作者通道需要联网验证本机，请检查网络后重试。", true);
        return;
      }
      try { await listRefresh; } catch (e) {}
      if (revoked.indexOf(h) >= 0 || bannedQQ(qq)) {
        setMsg("这个编号已被注销。", true);
        submitEl.disabled = false;
        return;
      }
    } else {
      try { await listRefresh; } catch (e) {}
      if (revoked.indexOf(h) >= 0 || bannedQQ(qq)) {
        setMsg("这个编号已被注销。", true);
        submitEl.disabled = false;
        return;
      }
      if (creatorLogin) {
        submitEl.disabled = false;
        setMsg("制作者通道需要联网验证本机，请检查网络后重试。", true);
        return;
      }
    }
'''
    if old_submit not in js:
        raise RuntimeError("access-gate submit() changed; update optimizer before deploy")
    js = js.replace(old_submit, new_submit, 1)

    start = js.index("  async function verifySavedSession(saved) {")
    end = js.index("  function requireAccess(cb) {", start)
    new_verify = '''  async function verifySavedSession(saved) {
    var savedQQ = "";
    try { savedQQ = store.getItem(QQ_KEY) || ""; } catch (e) {}
    var creatorSaved = CREATOR_HASHES.indexOf(String(saved).toLowerCase()) >= 0 || isCreatorPass();
    if (creatorSaved) {
      saved = CREATOR_CANONICAL;
      savedQQ = CREATOR_QQ;
      try { store.setItem(PASS_KEY, saved); store.setItem(QQ_KEY, CREATOR_QQ); } catch (e) {}
    }
    if (BANNED_HASHES.indexOf(String(saved).toLowerCase()) >= 0 || bannedQQ(savedQQ)) {
      kickSession("这个编号已被注销。");
      return;
    }
    /* 名单刷新与设备校验并行：慢网时不再先卡在拉 GitHub 名单 */
    var listRefresh = refreshList(true).catch(function () {});
    var token = savedToken();
    if (deviceEnabled()) {
      var creatorBound = false;
      try { creatorBound = store.getItem(CREATOR_BOUND_KEY) === "1"; } catch (e) {}
      if (creatorSaved && (!creatorBound || !token || token.indexOf("local:") === 0)) {
        var ca = null;
        try { ca = await deviceApi("/access", { qq: CREATOR_QQ, code: CREATOR_QQ, deviceId: deviceId() }); } catch (e) {}
        if (ca && ca.data) {
          if (ca.data.ok && ca.data.token) {
            passToken(saved, CREATOR_QQ, ca.data.token);
            try { store.setItem(CREATOR_BOUND_KEY, "1"); } catch (e) {}
            return;
          }
          if (ca.data.reason === "bound") { kickSession("此编号已绑定其他设备，请联系作者解绑。"); return; }
          if (ca.data.reason === "revoked") { kickRevoked(); return; }
          if (ca.data.reason === "invalid") { kickSession("制作者通道尚未就绪，请稍后再试。"); return; }
        }
        try { await listRefresh; } catch (e) {}
        if (revoked.indexOf(String(saved).toLowerCase()) >= 0 || bannedQQ(savedQQ)) { kickRevoked(); return; }
        askReenter("制作者通道需要联网验证本机，请联网后重新进入。", CREATOR_QQ);
        return;
      }
      if (token.indexOf("local:") === 0) {
        if (!savedQQ) {
          askReenter("请重新输入一次 QQ 号和审核编号，完成本机绑定。", "");
          return;
        }
        var br = null;
        try {
          br = await deviceApi("/bind", { hash: saved, qq: savedQQ, deviceId: deviceId() });
        } catch (e) {}
        if (br && br.data) {
          var bd = br.data;
          if (bd.ok && bd.token) { passToken(saved, savedQQ, bd.token); return; }
          if (bd.reason === "revoked") { kickSession("这个编号已被注销。"); return; }
          if (bd.reason === "bound") { kickSession("此编号已绑定其他设备，请联系作者解绑。"); return; }
          if (bd.reason === "invalid") {
            askReenter("请重新输入一次 QQ 号和审核编号，完成本机绑定。", savedQQ);
            return;
          }
        }
        try { await listRefresh; } catch (e) {}
        if (passBlocked(saved, savedQQ)) { kickRevoked(); return; }
        finish();
        return;
      }
      if (!token) {
        askReenter("请重新填写一次 QQ 号和审核编号，完成本机绑定。", savedQQ);
        return;
      }
      var chk = await checkDeviceBinding();
      if (chk.ok) {
        if (chk.skipped) {
          try { await listRefresh; } catch (e) {}
          if (passBlocked(saved, savedQQ)) { kickRevoked(); return; }
        }
        finish();
        return;
      }
      if (chk.reason === "revoked") { kickRevoked(); return; }
      askReenter(chk.msg || "本机授权已失效，请重新填写 QQ 号和审核编号。", savedQQ);
      return;
    }
    try { await listRefresh; } catch (e) {}
    if (revoked.indexOf(String(saved).toLowerCase()) >= 0 || bannedQQ(savedQQ)) {
      kickSession("这个编号已被注销。");
      return;
    }
    if (token.indexOf("local:") === 0) {
      finish();
      return;
    }
    if (!token) {
      askReenter("请重新填写一次，完成设备绑定。", savedQQ);
      return;
    }
    var chkOld = null;
    try {
      chkOld = await api("/check", { token: token, deviceId: deviceId() });
    } catch (e) {}
    if (chkOld && chkOld.data) {
      if (chkOld.data.ok) { finish(); return; }
      askReenter("本机记录已失效，请重新填写。", savedQQ);
      return;
    }
    if (!open) showGate();
    setMsg("验证服务连接失败，请确认电脑后端开着、手机和电脑在同一 WiFi。", true);
    if (submitEl) submitEl.disabled = false;
  }

'''
    js = js[:start] + new_verify + js[end:]
    assert js != orig
    return js


def optimize(site: pathlib.Path) -> dict:
    html_path = site / "after.html"
    html = read_text(html_path)

    # 1) Bundle stylesheets in original document order (all live in css/, so
    #    relative url(...) references stay valid in the merged css/ bundle).
    css_tags = list(LINK_RE.finditer(html))
    css_urls = []
    for m in css_tags:
        hm = HREF_RE.search(m.group(0))
        if hm and is_local(hm.group(1)):
            css_urls.append(hm.group(1))
    if len(css_urls) < 10:
        raise RuntimeError("expected >=10 local stylesheets, got %d" % len(css_urls))
    css_parts = []
    for url in css_urls:
        p = asset_path(site, url)
        if not p.is_file():
            raise RuntimeError("missing stylesheet %s" % url)
        css_parts.append("/* ==== %s ==== */\n%s\n" % (url.split("?", 1)[0], read_text(p)))
    css_bytes = "".join(css_parts).encode("utf-8")
    css_bytes = esbuild_minify("css", css_bytes)
    css_name = "css/after.bundle.%s.css" % sha8(css_bytes)
    (site / css_name).write_bytes(css_bytes)

    for m in reversed(css_tags):
        hm = HREF_RE.search(m.group(0))
        if hm and is_local(hm.group(1)):
            html = html[:m.start()] + html[m.end():]
    gate_cfg_inline = ""
    cfg_path = site / "gate-config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(read_text(cfg_path))
            if isinstance(cfg, dict) and cfg:
                gate_cfg_inline = (
                    "<script>window.AFTER_GATE_CONFIG=%s;</script>\n"
                    % json.dumps(cfg, ensure_ascii=False, separators=(",", ":"))
                )
        except Exception:
            pass
    preconnect = (
        gate_cfg_inline +
        '<link rel="preconnect" href="https://after-gate.loc.cc" crossorigin />\n'
        '<link rel="dns-prefetch" href="https://after-gate.loc.cc" />\n'
        '<link rel="stylesheet" href="%s" />\n' % css_name
    )
    body_at = html.lower().find("<body")
    if body_at < 0:
        raise RuntimeError("no <body> in after.html")
    html = html[:body_at] + preconnect + html[body_at:]

    # 2) Bundle startup scripts in exact original order.  Only static local
    #    <script src=...> tags are touched; inline scripts stay in place.
    script_matches = []
    for m in SCRIPT_RE.finditer(html):
        url = m.group(1)
        if is_local(url):
            script_matches.append((m, url))
    if len(script_matches) < 20:
        raise RuntimeError("expected >=20 local scripts, got %d" % len(script_matches))
    js_parts = []
    access_patched = False
    for m, url in script_matches:
        p = asset_path(site, url)
        if not p.is_file():
            raise RuntimeError("missing script %s" % url)
        code = read_text(p)
        if url.split("?", 1)[0].endswith("js/access-gate.js"):
            code = patch_access_gate(code)
            access_patched = True
        js_parts.append(";\n/* ==== %s ==== */\n%s\n" % (url.split("?", 1)[0], code))
    if not access_patched:
        raise RuntimeError("access-gate.js was not in startup scripts")
    js_bytes = "".join(js_parts).encode("utf-8")
    js_bytes = esbuild_minify("js", js_bytes)
    js_name = "js/after.bundle.%s.js" % sha8(js_bytes)
    (site / js_name).write_bytes(js_bytes)

    first_pos = script_matches[0][0].start()
    out = []
    last = 0
    for m, _ in script_matches:
        out.append(html[last:m.start()])
        last = m.end()
    out.append(html[last:])
    html = "".join(out)
    first_tag_open = html.find("<script", first_pos)
    # The first remaining <script> after the removed tags is the inline
    # AFTER_STATIC marker; insert the bundle directly after its closing tag.
    if first_tag_open >= 0 and "AFTER_STATIC" in html[first_tag_open:first_tag_open + 200]:
        insert_at = html.find("</script>", first_tag_open) + len("</script>")
    else:
        insert_at = first_pos
    html = html[:insert_at] + '\n<script src="%s"></script>' % js_name + html[insert_at:]
    html = html.replace(
        '<link rel="stylesheet" href="%s" />' % css_name,
        '<link rel="preload" as="script" href="%s" />\n<link rel="stylesheet" href="%s" />' % (js_name, css_name),
    )

    # 3) Defer assets that only belong to the hidden punishment modal.
    html = html.replace(
        '<video id="lovePunishVideo" src="assets/love/smash.mp4" playsinline preload="auto"></video>',
        '<video id="lovePunishVideo" src="assets/love/smash.mp4" playsinline preload="none"></video>',
    )
    html = html.replace(
        '<img id="lovePunishImg" src="assets/love/1795705433864.jpeg" alt="" />',
        '<img id="lovePunishImg" src="assets/love/1795705433864.jpeg" alt="" loading="lazy" decoding="async" />',
    )

    # 4) Native lazy-load for below-the-fold / hidden-panel images that are real
    #    <img src> tags (the JS preloads stay untouched).  Old WebViews ignore it.
    img_re = re.compile(r"<img\b[^>]*>", re.I)
    lazy_count = 0

    # Keep simple: insert before the closing '>' (HTML allows any attribute order).
    def add_lazy_simple(m):
        nonlocal lazy_count
        tag = m.group(0)
        if re.search(r"\bloading\s*=", tag, re.I):
            return tag
        if not re.search(r"\bsrc\s*=", tag, re.I):
            return tag
        lazy_count += 1
        return tag[:-1].rstrip() + ' loading="lazy" decoding="async">'

    html = img_re.sub(add_lazy_simple, html)

    # 5) Service worker: returning visitors (and players hitting a bad GitHub
    #    Pages day) boot from the local cache; API/config files stay live.
    site_ver = sha8((js_name + css_name + gate_cfg_inline + html).encode("utf-8"))
    sw_cache = "after-static-" + site_ver
    sw_js = """/* EmptyBox AFTER static cache - generated at deploy time */
const CACHE = %s;
const CORE = ['./', './index.html', './after.html', './%s', './%s'].map(function (u) { return new URL(u, self.location.href).href; });
self.addEventListener('install', function (event) {
  event.waitUntil((async function () {
    const cache = await caches.open(CACHE);
    await Promise.all(CORE.map(async function (u) {
      try {
        const res = await fetch(u, { cache: 'default' });
        if (res && res.ok) await cache.put(u, res.clone());
      } catch (e) {}
    }));
    await self.skipWaiting();
  })());
});
self.addEventListener('activate', function (event) {
  event.waitUntil((async function () {
    const keys = await caches.keys();
    await Promise.all(keys.filter(function (k) { return k.indexOf('after-static-') === 0 && k !== CACHE; }).map(function (k) { return caches.delete(k); }));
    await self.clients.claim();
  })());
});
function skipPath(url) {
  return /(?:whitelist\\.json|gate-config\\.json|version\\.json|\\/sw\\.js)$/i.test(url.pathname) ||
    /\\.(?:mp3|mp4|webm|ogg|wav|m4a)$/i.test(url.pathname);
}
self.addEventListener('fetch', function (event) {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (skipPath(url)) return;
  const isNav = req.mode === 'navigate';
  event.respondWith((async function () {
    const cache = await caches.open(CACHE);
    if (isNav) {
      const navKey = url.origin + url.pathname;
      let cached = await cache.match(navKey, { ignoreSearch: true });
      if (!cached) cached = await cache.match(url.origin + '/', { ignoreSearch: true });
      if (cached) return cached;
      try {
        const res = await fetch(req);
        if (res && res.ok) await cache.put(navKey, res.clone());
        return res;
      } catch (e) {
        return new Response('offline', { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
      }
    }
    const cached = await cache.match(req, { ignoreSearch: true });
    if (cached) return cached;
    try {
      const res = await fetch(req);
      if (res && res.ok) await cache.put(req, res.clone());
      return res;
    } catch (e) {
      const fallback = await cache.match(req, { ignoreSearch: true });
      if (fallback) return fallback;
      throw e;
    }
  })());
});
""" % (json.dumps(sw_cache), css_name, js_name)
    (site / "sw.js").write_text(sw_js, encoding="utf-8", newline="\n")
    sw_reg = (
        "<script>(function(){if('serviceWorker' in navigator&&"
        "(location.protocol==='https:'||location.hostname==='localhost'||location.hostname==='127.0.0.1')){"
        "navigator.serviceWorker.register('./sw.js',{updateViaCache:'none'}).catch(function(){});"
        "}})();</script>\n"
    )
    if "</body>" in html:
        html = html.replace("</body>", sw_reg + "</body>", 1)
    else:
        html = html + sw_reg

    html_bytes = html.encode("utf-8")
    html_path.write_bytes(html_bytes)
    # Root URL now opens the app directly instead of paying for a 0-second
    # meta-refresh redirect after a whole extra GitHub Pages round-trip.
    (site / "index.html").write_bytes(html_bytes)

    return {
        "css": [css_name, len(css_bytes), len(css_urls)],
        "js": [js_name, len(js_bytes), len(script_matches)],
        "html": len(html_bytes),
        "lazy_imgs": lazy_count,
        "inline_gate_cfg": bool(gate_cfg_inline),
    }


if __name__ == "__main__":
    site_dir = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "_site")
    info = optimize(site_dir)
    print("optimize_pages_entry:", info)