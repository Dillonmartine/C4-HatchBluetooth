--[[
  Hatch Rest (Gen 1) - Control4 panel driver
  ------------------------------------------
  One tile in the room (uibutton proxy). Tapping it opens a full-screen
  control panel (WebView) that ships inside this .c4z under www/ui/.

      Navigator --WebView--> controller://driver/hatch_rest_panel/ui/index.html
                                   |  page <-> this driver through Navigator's own
                                   |  connection (window.C4.sendCommand -> UIRequest,
                                   |  C4:SendDataToUI -> window.onDataToUi)
                                   v
                              this driver --HTTP--> Pi bridge --BLE--> Hatch

  Because everything rides Navigator's connection to the controller, the panel
  works wherever the Control4 app works (including away from home).

  A small LAN-only HTTP API is also kept so the page can be opened in a desktop
  browser for testing ("Panel Test URL"); it requires a per-driver key.
  The page never sees the bridge token.
]]

DRIVER_VERSION = "4.0.3"
PROXY          = 5001
PKG_DEFAULT    = "hatch_rest_panel"
PORT_BASE      = 18000

local SOUNDS = {
  { "noise",    "White noise" },
  { "ocean",    "Ocean" },
  { "rain",     "Rain" },
  { "wind",     "Wind" },
  { "stream",   "Stream" },
  { "dryer",    "Dryer" },
  { "bird",     "Birds" },
  { "crickets", "Crickets" },
  { "brahms",   "Lullaby" },
  { "twinkle",  "Twinkle" },
  { "rockabye", "Rock-a-bye" },
  { "none",     "No sound" },
}

local g = {
  online = nil, status = "Starting",
  power = false, brightness = 0, rgb = { 255, 255, 255 }, gradient = false,
  volume = 0, sound = "none",
  scenes = {},
  icon = nil,
  pollTimer = nil, sceneTimer = nil,
  serverPort = nil, pendingClose = {},
  rev = 0,               -- bumps on every state change; page uses it to skip redraws
}

-------------------------------------------------------------------------------
-- utils
-------------------------------------------------------------------------------

local function dbg(fmt, ...)
  if Properties["Debug Mode"] == "On" then print(string.format("[Hatch] " .. fmt, ...)) end
end
local function trim(s) return (tostring(s or ""):gsub("^%s+", ""):gsub("%s+$", "")) end
local function clamp(v, lo, hi)
  v = tonumber(v) or 0
  if v < lo then return lo elseif v > hi then return hi end
  return v
end
local function round(v) return math.floor((tonumber(v) or 0) + 0.5) end
local function cancel(t) if t then pcall(function() t:Cancel() end) end return nil end
local function hex(r, gg, b) return string.format("%02x%02x%02x", r, gg, b) end
local function urlEncode(s)
  return (tostring(s):gsub("[^%w%-_%.~,]", function(c) return string.format("%%%02X", string.byte(c)) end))
end
local function urlDecode(s)
  s = tostring(s or ""):gsub("+", " ")
  return (s:gsub("%%(%x%x)", function(h) return string.char(tonumber(h, 16)) end))
end
local function soundLabel(v)
  for _, s in ipairs(SOUNDS) do if s[1] == v then return s[2] end end
  return v
end

local function setStatus(s)
  if g.status ~= s then
    g.rev = g.rev + 1
    -- problems always go to the Lua log (not just in Debug Mode); the panel only sees online/offline
    if s ~= "Online" and s ~= "Starting" and s ~= "Testing..." then print("[Hatch] " .. s) end
  end
  g.status = s
  C4:UpdateProperty("Status", s)
  dbg("status: %s", s)
end

-------------------------------------------------------------------------------
-- state -> Control4 (tile icon, variables, properties)
-------------------------------------------------------------------------------

local function setOnline(on)
  if g.online ~= on then
    g.online = on; g.rev = g.rev + 1
    if pushState then pushState() end
  end
end

local pushState  -- forward declaration (defined with the panel code)

local function publish()
  g.rev = g.rev + 1
  local icon = g.power and "on" or "off"
  if icon ~= g.icon then
    g.icon = icon
    C4:SendToProxy(PROXY, "ICON_CHANGED", { icon = icon })
  end
  C4:SetVariable("POWER", g.power and "1" or "0")
  C4:SetVariable("BRIGHTNESS", tostring(round(g.brightness)))
  C4:SetVariable("VOLUME", tostring(round(g.volume)))
  C4:SetVariable("SOUND", g.sound)
  C4:UpdateProperty("Power", g.power and "On" or "Off")
  C4:UpdateProperty("Brightness", tostring(round(g.brightness)) .. "%")
  C4:UpdateProperty("Color", g.gradient and "gradient" or ("#" .. hex(g.rgb[1], g.rgb[2], g.rgb[3])))
  C4:UpdateProperty("Volume", tostring(round(g.volume)) .. "%")
  C4:UpdateProperty("Sound", soundLabel(g.sound))
  if pushState then pushState() end
end

local function applyState(t)
  if type(t) ~= "table" then return end
  local states, errs = {}, {}
  if t.power ~= nil then
    states = { t }
  else
    for name, s in pairs(t) do
      if type(s) == "table" and s.power ~= nil then table.insert(states, s)
      elseif type(s) == "table" and s.error then table.insert(errs, name) end
    end
  end
  if #states == 0 then return end
  local pick, anyOn = states[1], false
  for _, s in ipairs(states) do if s.power then anyOn = true; if not pick.power then pick = s end end end

  g.power = anyOn
  g.brightness = tonumber(pick.brightness_pct) or 0
  g.volume = tonumber(pick.volume_pct) or 0
  g.rgb = { tonumber(pick.red) or 0, tonumber(pick.green) or 0, tonumber(pick.blue) or 0 }
  g.gradient = pick.gradient == true
  g.sound = tostring(pick.sound or "none")
  setOnline(true)
  publish()
  if #errs > 0 then setStatus("Partial: unreachable " .. table.concat(errs, ", ")) else setStatus("Online") end
  C4:UpdateProperty("Last Update", os.date("%Y-%m-%d %H:%M:%S"))
end

-------------------------------------------------------------------------------
-- HTTP client -> Pi bridge
-------------------------------------------------------------------------------

local function baseUrl()
  local ip, port = trim(Properties["Bridge IP Address"]), trim(Properties["Bridge Port"])
  if ip == "" then return nil end
  return "http://" .. ip .. ":" .. (port ~= "" and port or "8080")
end

local function deviceName()
  local d = trim(Properties["Hatch Device Name"]):lower()
  return d ~= "" and d or "all"
end

local function handleBridgeError(code, body, data, err)
  if (err and err ~= "") or code == 0 then
    setOnline(false); setStatus("Bridge unreachable: " .. tostring(err or "no response"))
  elseif code == 401 then
    setOnline(false); setStatus("Bridge rejected token (401). Check API Token.")
  elseif code == 404 then
    setStatus("Bridge 404: " .. tostring(body and body.detail or data))
  elseif code == 503 then
    setOnline(false)
    setStatus("Hatch unreachable: " .. tostring(body and (body.detail or "all devices unreachable") or data))
  else
    setStatus("Bridge error " .. code .. ": " .. tostring(data))
  end
end

-- raw=true: path is not prefixed with /<device>
local function request(method, path, bodyTbl, onOk, raw)
  local base = baseUrl()
  if not base then setStatus("Set Bridge IP Address"); return end
  local url = base .. (raw and "" or ("/" .. urlEncode(deviceName()))) .. path
  local headers = { ["Authorization"] = "Bearer " .. trim(Properties["API Token"]) }
  dbg("-> %s %s", method, url)
  local cb = function(_t, data, code, _h, err)
    code = tonumber(code) or 0
    local ok, body = pcall(C4.JsonDecode, C4, data or "")
    if not ok then body = nil end
    dbg("<- %s %d", path, code)
    if code == 200 and not (err and err ~= "") then
      if onOk then onOk(body) else applyState(body) end
    else
      handleBridgeError(code, body, data, err)
    end
  end
  if method == "GET" then
    C4:urlGet(url, headers, false, cb)
  else
    headers["Content-Type"] = "application/json"
    C4:urlPost(url, bodyTbl and C4:JsonEncode(bodyTbl) or "", headers, false, cb)
  end
end

local function refresh()
  local live = Properties["Poll Mode"] == "Live (uses Bluetooth)"
  request("GET", live and "/status" or "/status?cached=true")
end

local function refreshScenes()
  request("GET", "/scenes", nil, function(body)
    local names, dev = {}, deviceName()
    local src = body and ((body.effective and body.effective[dev]) or body.global) or {}
    for k, _ in pairs(src) do table.insert(names, tostring(k)) end
    table.sort(names, function(a, b)
      local order = { bedtime = 1, nap = 2, nightlight = 3, wake = 4, off = 99 }
      local oa, ob = order[a] or 50, order[b] or 50
      if oa ~= ob then return oa < ob end
      return a < b
    end)
    g.scenes = names
    g.rev = g.rev + 1
  end, true)
end

local function startPolling()
  g.pollTimer = cancel(g.pollTimer)
  local secs = tonumber(Properties["Poll Interval (sec)"]) or 30
  if secs > 0 then g.pollTimer = C4:SetTimer(secs * 1000, function() refresh() end, true) end
end

-------------------------------------------------------------------------------
-- actions (shared by panel, programming)
-------------------------------------------------------------------------------

local A = {}

function A.power(v)
  local on
  if v == "toggle" then on = not g.power else on = (v == "on" or v == "1" or v == true) end
  if on then
    local scene = trim(Properties["On Scene"])
    if not g.power and scene ~= "" then request("POST", "/scene/" .. urlEncode(scene))
    else request("POST", "/power/on") end
  else
    request("POST", "/power/off")
  end
  g.power = on
  publish()
end

function A.brightness(v)
  v = round(clamp(v, 0, 100))
  if v == 0 then
    -- light dark, keep sound running (power stays on)
    request("POST", "/brightness/0")
  elseif not g.power then
    request("POST", "/state", { power = true, brightness = v })
    g.power = true
  else
    request("POST", "/brightness/" .. v)
  end
  g.brightness = v
  publish()
end

function A.color(v)
  v = trim(v):gsub("^#", ""):lower()
  if v == "gradient" then
    g.gradient = true
  elseif v:match("^%x%x%x%x%x%x$") then
    g.gradient = false
    g.rgb = { tonumber(v:sub(1, 2), 16), tonumber(v:sub(3, 4), 16), tonumber(v:sub(5, 6), 16) }
  else
    return false
  end
  request("POST", "/color/" .. v)
  publish()
end

function A.volume(v)
  v = round(clamp(v, 0, 100))
  request("POST", "/volume/" .. v)
  g.volume = v
  publish()
end

function A.sound(v)
  v = trim(v):lower():gsub("%s+", "")
  if v == "" then return false end
  request("POST", "/sound/" .. urlEncode(v))
  g.sound = v
  publish()
end

function A.scene(v)
  v = trim(v)
  if v == "" then return false end
  request("POST", "/scene/" .. urlEncode(v))
end

function A.identify() request("POST", "/identify") end
function A.refresh() refresh(); refreshScenes() end

-------------------------------------------------------------------------------
-- Panel: URL + key
-------------------------------------------------------------------------------

local function newKey()
  math.randomseed(os.time() + (C4:GetDeviceID() or 0) * 7919)
  local t = {}
  for i = 1, 6 do t[i] = string.format("%04x", math.random(0, 65535)) end
  PersistData = PersistData or {}
  PersistData.panelKey = table.concat(t)
  return PersistData.panelKey
end

local function panelKey()
  PersistData = PersistData or {}
  return PersistData.panelKey or newKey()
end

local function controllerIP()
  local o = trim(Properties["Controller IP Override"])
  if o ~= "" then return o end
  local ok, ip = pcall(function() return C4:GetControllerNetworkAddress() end)
  if ok and ip and ip ~= "" then return ip end
  return "127.0.0.1"
end

local function packageName()
  local ok, f = pcall(function() return C4:GetDriverFileName() end)
  if ok and f and f ~= "" then return (tostring(f):gsub("%.c4z$", "")) end
  return PKG_DEFAULT
end

local function panelPort()
  local p = tonumber(Properties["Test Port"]) or 0
  if p > 0 then return p end
  return PORT_BASE + ((tonumber(C4:GetDeviceID()) or 0) % 1000)
end

-- What Navigator opens: resolved by Navigator through its own controller connection.
-- ?d= tells the page which driver it belongs to: SendDataToUI pushes from every
-- Hatch driver reach every open panel, so the page filters on this id.
local function webviewUrl()
  return string.format("controller://driver/%s/ui/index.html?d=%s", packageName(), tostring(C4:GetDeviceID()))
end

-- LAN-only link for testing the page in a desktop browser.
local function panelUrl()
  return string.format("http://%s/driver/%s/ui/index.html?p=%d&k=%s&v=%s",
    controllerIP(), packageName(), g.serverPort or panelPort(), panelKey(), DRIVER_VERSION)
end

local function publishUrl()
  local url = webviewUrl()
  C4:UpdateProperty("Panel Test URL", panelUrl())
  C4:SendToProxy(PROXY, "URL_CHANGED", { url = url })
  -- re-send the tile icon too; both are dropped if the proxy isn't ready yet
  C4:SendToProxy(PROXY, "ICON_CHANGED", { icon = g.power and "on" or "off" })
  dbg("panel url %s", url)
end

-- The uibutton proxy ignores URL_CHANGED sent before it's ready, so publish
-- a few seconds after start-up and once more later as a safety net.
local function publishUrlSoon()
  g.urlTimer1 = cancel(g.urlTimer1); g.urlTimer2 = cancel(g.urlTimer2)
  g.urlTimer1 = C4:SetTimer(3000, function() g.urlTimer1 = nil; publishUrl() end)
  g.urlTimer2 = C4:SetTimer(20000, function() g.urlTimer2 = nil; publishUrl() end)
end

-------------------------------------------------------------------------------
-- Panel: tiny HTTP API on the controller
-------------------------------------------------------------------------------

local function stateJson()
  local sounds = {}
  for _, s in ipairs(SOUNDS) do table.insert(sounds, { id = s[1], label = s[2] }) end
  local title = trim(Properties["Panel Title"])
  if title == "" then
    local ok, n = pcall(function() return C4:GetDeviceDisplayName(C4:GetProxyDevices()) end)
    title = (ok and n and n ~= "") and n or "Hatch"
  end
  return C4:JsonEncode({
    dev = tostring(C4:GetDeviceID()),
    rev = g.rev, title = title,
    online = g.online == true,
    power = g.power, brightness = round(g.brightness),
    color = hex(g.rgb[1], g.rgb[2], g.rgb[3]), gradient = g.gradient,
    volume = round(g.volume), sound = g.sound,
    sounds = sounds, scenes = g.scenes,
  })
end

local function parseQuery(qs)
  local t = {}
  for k, v in tostring(qs or ""):gmatch("([^&=?]+)=([^&]*)") do t[urlDecode(k)] = urlDecode(v) end
  return t
end

local function respond(handle, code, body, ctype)
  local reason = ({ [200] = "OK", [204] = "No Content", [400] = "Bad Request",
                    [403] = "Forbidden", [404] = "Not Found", [405] = "Method Not Allowed" })[code] or "OK"
  body = body or ""
  local resp = table.concat({
    "HTTP/1.1 ", code, " ", reason, "\r\n",
    "Content-Type: ", ctype or "application/json", "\r\n",
    "Access-Control-Allow-Origin: *\r\n",
    "Access-Control-Allow-Methods: GET, OPTIONS\r\n",
    "Cache-Control: no-store\r\n",
    "Connection: close\r\n",
    "Content-Length: ", #body, "\r\n\r\n", body,
  })
  C4:ServerSend(handle, resp)
  -- close shortly after so the send flushes
  g.pendingClose[handle] = C4:SetTimer(250, function()
    g.pendingClose[handle] = nil
    pcall(function() C4:ServerCloseClient(handle) end)
  end)
end

local CMDS = {
  power = A.power, brightness = A.brightness, color = A.color, volume = A.volume,
  sound = A.sound, scene = A.scene, identify = A.identify, refresh = A.refresh,
}

-- Run one panel action. Returns true, or false + reason.
local function runPanelAction(a, v)
  local f = CMDS[tostring(a or "")]
  if not f then return false, "unknown action" end
  dbg("panel %s %s", tostring(a), tostring(v))
  if f(v) == false then return false, "bad value" end
  return true
end

local function xmlEsc(s)
  return (tostring(s):gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"))
end

-- Payload for the page: JSON inside an XML element (UIRequest replies and
-- SendDataToUI both carry XML).
local function stateXml()
  return "<hatchpanel>" .. xmlEsc(stateJson()) .. "</hatchpanel>"
end

pushState = function()
  if not C4.SendDataToUI then return end
  local ok, err = pcall(function() C4:SendDataToUI(stateXml()) end)
  if not ok then dbg("SendDataToUI failed: %s", tostring(err)) end
end

local function paramsTable(tParams)
  if type(tParams) == "table" then
    -- some Navigators deliver the JSON string under a single key
    local only, count = nil, 0
    for k, v in pairs(tParams) do count = count + 1; only = v end
    if tParams.a == nil and count == 1 and type(only) == "string" and only:match("^%s*{") then
      local ok, t = pcall(C4.JsonDecode, C4, only)
      if ok and type(t) == "table" then return t end
    end
    return tParams
  end
  if type(tParams) == "string" and tParams ~= "" then
    local ok, t = pcall(C4.JsonDecode, C4, tParams)
    if ok and type(t) == "table" then return t end
  end
  return {}
end

-- Called by Navigator when the page does window.C4.sendCommand(cmd, params, false, true).
-- The returned XML is delivered to the page's window.onDataToUi().
local seenUI = {}
function UIRequest(strCommand, tParams)
  if not seenUI[strCommand] then
    seenUI[strCommand] = true
    print("[Hatch] panel request via Navigator: " .. tostring(strCommand) .. " (params type " .. type(tParams) .. ")")
  end
  local ok, ret = pcall(function()
    if strCommand == "HATCH_STATE" then
      return stateXml()
    elseif strCommand == "HATCH_LOG" then
      local p = paramsTable(tParams)
      print("[Hatch panel] " .. tostring(p.m or ""))
      return "<hatchpanel/>"
    elseif strCommand == "HATCH_CMD" then
      local p = paramsTable(tParams)
      local done, why = runPanelAction(p.a, p.v)
      if not done then print("[Hatch] panel command rejected: " .. tostring(p.a) .. " (" .. tostring(why) .. ")") end
      return stateXml()
    end
    return "<hatchpanel/>"
  end)
  if ok then return ret end
  print("[Hatch] UIRequest error: " .. tostring(ret))
  return "<hatchpanel/>"
end

function HandlePanelRequest(handle, data)
  local method, target = tostring(data):match("^(%u+)%s+(%S+)%s+HTTP/")
  if not method then return respond(handle, 400, '{"error":"bad request"}') end
  if method == "OPTIONS" then return respond(handle, 204, "") end
  if method ~= "GET" then return respond(handle, 405, '{"error":"GET only"}') end

  local path, qs = target:match("^([^?]*)%??(.*)$")
  local q = parseQuery(qs)
  if q.k ~= panelKey() then
    print("[Hatch] panel request with invalid key from " .. tostring(g.lastClient or "?"))
    return respond(handle, 403, '{"error":"forbidden"}')
  end

  if path == "/api/state" then
    return respond(handle, 200, stateJson())
  elseif path == "/api/cmd" then
    local ok, why = runPanelAction(q.a, q.v)
    if not ok then return respond(handle, 400, '{"error":"' .. why .. '"}') end
    return respond(handle, 200, stateJson())
  end
  return respond(handle, 404, '{"error":"not found"}')
end

local function startServer()
  if g.serverPort then pcall(function() C4:DestroyServer(g.serverPort) end) end
  local port = panelPort()
  local ok, err = C4:CreateServer(port, "\r\n\r\n", false, "hatchpanel")
  if ok then
    g.serverPort = port
    dbg("panel API listening on %d", port)
  else
    g.serverPort = nil
    setStatus("Panel port " .. port .. " unavailable: " .. tostring(err) .. " (set Test Port)")
  end
  C4:UpdateProperty("Panel Test URL", panelUrl())
end

function OnServerStatusChanged(port, status, identifier)
  dbg("server %s %s", tostring(port), tostring(status))
end

function OnServerConnectionStatusChanged(handle, port, status, address, identifier) end

function OnServerDataIn(handle, data, address, port, identifier)
  g.lastClient = address
  local ok, err = pcall(HandlePanelRequest, handle, data)
  if not ok then
    print("[Hatch] panel request error: " .. tostring(err))
    pcall(respond, handle, 400, '{"error":"internal"}')
  end
end

-------------------------------------------------------------------------------
-- Control4 entry points
-------------------------------------------------------------------------------

function ReceivedFromProxy(idBinding, strCommand, tParams)
  dbg("proxy cmd %s", tostring(strCommand))
  -- Tile tap is handled by Navigator (opens the web view). Republish URL on request.
  if strCommand == "GET_URL" or strCommand == "REFRESH" then publishUrl() end
end

function ExecuteCommand(strCommand, tParams)
  tParams = tParams or {}
  if strCommand == "LUA_ACTION" then
    local a = tParams.ACTION
    if a == "TEST" then setStatus("Testing..."); A.refresh()
    elseif a == "IDENTIFY" then A.identify()
    elseif a == "REFRESH" then A.refresh(); publishUrl()
    elseif a == "REPUBLISH" then publishUrl()
    elseif a == "NEW_KEY" then newKey(); publishUrl()
    end
    return
  end
  if strCommand == "TURN_ON" then A.power("on")
  elseif strCommand == "TURN_OFF" then A.power("off")
  elseif strCommand == "TOGGLE" then A.power("toggle")
  elseif strCommand == "VOLUME_UP" then A.volume(g.volume + (tonumber(Properties["Volume Step"]) or 10))
  elseif strCommand == "VOLUME_DOWN" then A.volume(g.volume - (tonumber(Properties["Volume Step"]) or 10))
  elseif strCommand == "SET_VOLUME" then A.volume(tParams["Volume"])
  elseif strCommand == "SET_BRIGHTNESS" then A.brightness(tParams["Brightness"])
  elseif strCommand == "SET_COLOR" then A.color(tParams["Color"])
  elseif strCommand == "PLAY_SOUND" then A.sound(tParams["Sound"])
  elseif strCommand == "RUN_SCENE" then A.scene(tParams["Scene"])
  elseif strCommand == "IDENTIFY" then A.identify()
  elseif strCommand == "REFRESH" then A.refresh()
  end
end

function OnPropertyChanged(strProperty)
  dbg("property %s = %s", strProperty, tostring(Properties[strProperty]))
  if strProperty == "Poll Interval (sec)" then startPolling()
  elseif strProperty == "Test Port" then startServer(); publishUrl()
  elseif strProperty == "Controller IP Override" or strProperty == "Panel Title" then publishUrl(); g.rev = g.rev + 1
  elseif strProperty == "Bridge IP Address" or strProperty == "Bridge Port" or strProperty == "API Token"
      or strProperty == "Hatch Device Name" or strProperty == "Poll Mode" then
    g.online = nil
    A.refresh()
  end
end

function OnDriverInit()
  C4:AddVariable("POWER", "0", "BOOL", true, false)
  C4:AddVariable("BRIGHTNESS", "0", "NUMBER", true, false)
  C4:AddVariable("VOLUME", "0", "NUMBER", true, false)
  C4:AddVariable("SOUND", "none", "STRING", true, false)
end

function OnDriverLateInit()
  C4:UpdateProperty("Driver Version", DRIVER_VERSION)
  setStatus("Starting")
  publish()
  startServer()          -- not allowed during OnDriverInit
  publishUrlSoon()
  startPolling()
  A.refresh()
  g.sceneTimer = C4:SetTimer(10 * 60 * 1000, function() refreshScenes() end, true)
end

function OnDriverDestroyed()
  g.pollTimer = cancel(g.pollTimer)
  g.sceneTimer = cancel(g.sceneTimer)
  g.urlTimer1 = cancel(g.urlTimer1); g.urlTimer2 = cancel(g.urlTimer2)
  for h, t in pairs(g.pendingClose) do cancel(t) end
  if g.serverPort then pcall(function() C4:DestroyServer(g.serverPort) end) end
end
