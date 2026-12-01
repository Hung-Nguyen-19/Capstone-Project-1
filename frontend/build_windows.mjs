/**
 * Pure-JS Windows builder for NetTopoAI frontend.
 * Compiles EnterpriseTopologyMap.tsx (V7 Page 2) + App.tsx (Phase 2C RAG 5000 + GPT Chatbot Page 5)
 * + styles.css + overrides.css + enterprise-topology.css into dist/assets.
 */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(__dirname, '..', '..', '..', '..')
const v7FrontendDir = path.join(repoRoot, 'NetTopoAI_Frontend_Trang2_Topology_DoanhNghiep_CongTrangThai_V7', 'frontend')

// Base vendor bundle from V7 (contains all 32 lucide-react icons including Maximize2, Minus, Plus, RotateCcw)
const v7BundlePath = path.join(v7FrontendDir, 'dist', 'assets', 'index-C302PP_G.js')
const APP_MARKER = '/* __NETTOPOAI_APP_START__ */'

const rawV7 = fs.readFileSync(v7BundlePath, 'utf8')
let vendorPrefix = ''
const markerIdx = rawV7.indexOf(APP_MARKER)
if (markerIdx !== -1) {
  vendorPrefix = rawV7.slice(0, markerIdx)
} else {
  const dpIdx = rawV7.indexOf(',Dp=1670,Bp=1035')
  if (dpIdx === -1) {
    throw new Error('Could not locate EnterpriseTopologyMap boundary in V7 bundle')
  }
  vendorPrefix = rawV7.slice(0, dpIdx) + ';\n'
}

// 1. Transpile EnterpriseTopologyMap.tsx
let topoSource = fs.readFileSync(path.join(__dirname, 'src', 'EnterpriseTopologyMap.tsx'), 'utf8')
topoSource = topoSource
  .replace(/import\s+\{[^}]+\}\s+from\s+['"]react['"]\s*/g, '')
  .replace(/import\s+\{[^}]+\}\s+from\s+['"]lucide-react['"]\s*/g, '')
  .replace(/import\s+['"]\.\/enterprise-topology\.css['"]\s*/g, '')
  .replace(/export\s+const\s+/g, 'const ')
  .replace(/export\s+function\s+/g, 'function ')
  .replace(/export\s+default\s+function\s+EnterpriseTopologyMap/, 'function EnterpriseTopologyMap')
  .replace(/\bstatusOf\b/g, 'topoStatusOf')

// 2. Transpile App.tsx
let appSource = fs.readFileSync(path.join(__dirname, 'src', 'App.tsx'), 'utf8')
appSource = appSource
  .replace(/import\s+\{[^}]+\}\s+from\s+['"]react['"]\s*/g, '')
  .replace(/import\s+\{[^}]+\}\s+from\s+['"]ascii-reveal['"]\s*/g, '')
  .replace(/import\s+\{[\s\S]*?\}\s+from\s+['"]lucide-react['"]\s*/g, '')
  .replace(/import\s+EnterpriseTopologyMap\s+from\s+['"]\.\/EnterpriseTopologyMap['"]\s*/g, '')
  .replace(/export\s+default\s+function\s+App/, 'function om')

const combinedTsx = topoSource + '\n' + appSource
const transpiled = ts.transpileModule(combinedTsx, {
  compilerOptions: {
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.ESNext,
    jsx: ts.JsxEmit.React,
    jsxFactory: 'ie.createElement',
    jsxFragmentFactory: 'ie.Fragment',
  },
}).outputText

const bindings = `${APP_MARKER}
const { useCallback, useEffect, useMemo, useState } = ie;
const React = ie;
const AsciiReveal = il, AsciiSkeleton = vp;
const Activity = wp, AlertTriangle = Ip, ArrowUpRight = Ht, ExternalLink = Ht,
      Bot = ki, Check = Fs, ChevronDown = xd, CircleHelp = wd, CircleX = kp,
      Download = jp, Eye = Np, FileJson = kd, Filter = Cp, GitBranch = Bs,
      Globe2 = Sp, Layers3 = Mp, Maximize2 = Ep, Menu = _p, Minus = Pp,
      Moon = Tp, Network = ji, Plus = Lp, RefreshCw = jd, RotateCcw = zp,
      Search = bc, Server = Us, Settings2 = Rp, ShieldAlert = Si,
      Sparkles = Op, Sun = Ap, Terminal = Fp, X = Vs, Zap = $p;
`

const mountSuffix = `\nAh.createRoot(document.getElementById("root")).render(s.jsx(_h.StrictMode,{children:s.jsx(om,{})}));\n`
const finalJs = vendorPrefix + bindings + transpiled + mountSuffix

// Combine CSS: styles.css + overrides.css + enterprise-topology.css
const stylesRaw = fs.readFileSync(path.join(__dirname, 'src', 'styles.css'), 'utf8').replace("@import './overrides.css';", '')
const overridesRaw = fs.readFileSync(path.join(__dirname, 'src', 'overrides.css'), 'utf8')
const topoCssRaw = fs.readFileSync(path.join(__dirname, 'src', 'enterprise-topology.css'), 'utf8')
const finalCss = stylesRaw + '\n' + overridesRaw + '\n' + topoCssRaw

// Write to hehe/NetTopoAI_Dashboard/Implement/frontend/dist
fs.writeFileSync(path.join(__dirname, 'dist', 'assets', 'index-DLeWR49T.js'), finalJs, 'utf8')
fs.writeFileSync(path.join(__dirname, 'dist', 'assets', 'index-CYRpHXrU.css'), finalCss, 'utf8')

// Also sync to V7 frontend/dist so both folders have the exact same V7 Topology + Phase 2C RAG/GPT Chatbot!
if (fs.existsSync(v7FrontendDir)) {
  fs.copyFileSync(path.join(__dirname, 'src', 'App.tsx'), path.join(v7FrontendDir, 'src', 'App.tsx'))
  fs.copyFileSync(path.join(__dirname, 'src', 'overrides.css'), path.join(v7FrontendDir, 'src', 'overrides.css'))
  fs.writeFileSync(path.join(v7FrontendDir, 'dist', 'assets', 'index-C302PP_G.js'), finalJs, 'utf8')
  fs.writeFileSync(path.join(v7FrontendDir, 'dist', 'assets', 'index-Rz4hiAu0.css'), finalCss, 'utf8')
}

console.log('[build_windows] Rebuilt V7 Enterprise Topology + Phase 2C RAG/GPT Chatbot into dist/assets!')
