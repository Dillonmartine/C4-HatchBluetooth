--[[
  Hatch Rest (Gen 1) for Control4  -  one device, everything on it.
  Talks to the hatch-rest Raspberry Pi bridge over HTTP.

  Light V2 proxy (color):
      Tap / On / Off     -> Hatch master power (light + sound)
      Brightness slider  -> nightlight brightness  (0% = power off)
      Color wheel        -> nightlight color
  Extras tab:
      Sound list         -> none / white noise / ocean / ...
      Volume slider      -> sound volume %

  The Hatch has ONE power switch for light and sound. If it is on with the
  light dark (e.g. a "nap" scene: sound only), the device reports 1% so it
  still shows as On.
]]

DRIVER_VERSION = "2.0.1"
PROXY          = 5001

local SOUNDS = {   -- value (bridge name), label
  { "none",     "No sound" },
  { "noise",    "White noise" },
  { "dryer",    "Dryer" },
  { "ocean",    "Ocean" },
  { "wind",     "Wind" },
  { "rain",     "Rain" },
  { "stream",   "Stream" },
  { "bird",     "Birds" },
  { "crickets", "Crickets" },
  { "brahms",   "Lullaby (Brahms)" },
  { "twinkle",  "Twinkle" },
  { "rockabye", "Rock-a-bye" },
}

local GRADIENT_HEX = "fefefe"
local WHITE_XY = { 0.3127, 0.3290 }

local g = {
  online      = nil,
  power       = false,
  brightness  = 0,       -- %
  rgb         = { 255, 255, 255 },
  gradient    = false,
  volume      = 0,       -- %
  sound       = "none",

  level       = nil,     -- last level sent to proxy
  colorKey    = nil,     -- last color sent to proxy (rgb hex)
  xyForRgb    = {},      -- rgb hex -> xy the UI asked for (avoids wheel jitter)
  extrasSent  = nil,     -- last extras state xml sent

  pollTimer   = nil,
  lvlTimer    = nil, pendingLvl = nil,   -- debounce brightness drags
  volTimer    = nil, pendingVol = nil,   -- debounce volume drags
  holdTimer   = nil, holdRepeat = nil, holding = false,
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
local function setStatus(s) C4:UpdateProperty("Status", s); dbg("status: %s", s) end
local function urlEncodePath(s)
  return (tostring(s):gsub("[^%w%-_%.~,]", function(c) return string.format("%%%02X", string.byte(c)) end))
end
local function xmlEsc(s)
  return (tostring(s):gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"):gsub('"', "&quot;"))
end
local function hex(r, gg, b) return string.format("%02x%02x%02x", r, gg, b) end
local function soundLabel(v)
  for _, s in ipairs(SOUNDS) do if s[1] == v then return s[2] end end
  return v
end

-------------------------------------------------------------------------------
-- color: CIE 1931 xy <-> sRGB (Hatch takes saturated RGB; brightness is separate)
-------------------------------------------------------------------------------

local function gammaOut(c) if c <= 0.0031308 then return 12.92 * c end return 1.055 * c ^ (1 / 2.4) - 0.055 end
local function gammaIn(c)  if c <= 0.04045 then return c / 12.92 end return ((c + 0.055) / 1.055) ^ 2.4 end

function XYtoRGB(x, y)
  x, y = tonumber(x) or WHITE_XY[1], tonumber(y) or WHITE_XY[2]
  if C4.ColorXYtoRGB then
    local ok, r, gg, b = pcall(C4.ColorXYtoRGB, C4, x, y, 255, "srgb")
    if ok and r and gg and b then
      local m = math.max(r, gg, b, 1e-9)
      return round(r * 255 / m), round(gg * 255 / m), round(b * 255 / m)
    end
  end
  if y <= 0 then y = 1e-6 end
  local X, Y, Z = x / y, 1, (1 - x - y) / y
  local r = 3.2406 * X - 1.5372 * Y - 0.4986 * Z
  local gg = -0.9689 * X + 1.8758 * Y + 0.0415 * Z
  local b = 0.0557 * X - 0.2040 * Y + 1.0570 * Z
  r, gg, b = math.max(r, 0), math.max(gg, 0), math.max(b, 0)
  local m = math.max(r, gg, b, 1e-9)
  r, gg, b = gammaOut(r / m), gammaOut(gg / m), gammaOut(b / m)
  return round(r * 255), round(gg * 255), round(b * 255)
end

function RGBtoXY(r, gg, b)
  if C4.ColorRGBtoXY then
    local ok, x, y = pcall(C4.ColorRGBtoXY, C4, r, gg, b, 255, "srgb")
    if ok and x and y then return x, y end
  end
  r, gg, b = gammaIn(r / 255), gammaIn(gg / 255), gammaIn(b / 255)
  local X = 0.4124 * r + 0.3576 * gg + 0.1805 * b
  local Y = 0.2126 * r + 0.7152 * gg + 0.0722 * b
  local Z = 0.0193 * r + 0.1192 * gg + 0.9505 * b
  local s = X + Y + Z
  if s <= 0 then return WHITE_XY[1], WHITE_XY[2] end
  return X / s, Y / s
end

-------------------------------------------------------------------------------
-- Extras (Sound list + Volume slider)
-------------------------------------------------------------------------------

local function extrasSetupXml()
  local items = {}
  for _, s in ipairs(SOUNDS) do
    table.insert(items, string.format('<item text="%s" value="%s"/>', xmlEsc(s[2]), s[1]))
  end
  return table.concat({
    '<extras_setup><extra>',
    '<section label="Sound Machine">',
    string.format('<object type="list" id="sound" label="Sound" command="HATCH_SET_SOUND" value="%s">',
                  xmlEsc(g.sound)),
    '<list maxselections="1" minselections="1">', table.concat(items), '</list>',
    '</object>',
    string.format('<object type="slider" id="volume" label="Volume" command="HATCH_SET_VOLUME" '
               .. 'min="0" max="100" resolution="1" value="%d"/>', round(g.volume)),
    '</section>',
    '</extra></extras_setup>',
  })
end

local function extrasStateXml()
  return string.format(
    '<extras_state><extra><object id="sound" value="%s"/><object id="volume" value="%d"/></extra></extras_state>',
    xmlEsc(g.sound), round(g.volume))
end

local function sendExtrasSetup()
  C4:SendToProxy(PROXY, "EXTRAS_SETUP_CHANGED", { XML = extrasSetupXml() }, "NOTIFY")
end

local function sendExtrasState(force)
  local xml = extrasStateXml()
  if force or xml ~= g.extrasSent then
    g.extrasSent = xml
    C4:SendToProxy(PROXY, "EXTRAS_STATE_CHANGED", { XML = xml }, "NOTIFY")
  end
end

-------------------------------------------------------------------------------
-- state -> Control4
-------------------------------------------------------------------------------

local function setOnline(on)
  if g.online ~= on then
    g.online = on
    C4:SendToProxy(PROXY, "ONLINE_CHANGED", { STATE = on })
  end
end

local function currentLevel()
  if not g.power then return 0 end
  return math.max(1, round(g.brightness))   -- on with light dark still shows On
end

local function reportColor(force)
  local key = g.gradient and GRADIENT_HEX or hex(g.rgb[1], g.rgb[2], g.rgb[3])
  if not force and key == g.colorKey then return end
  g.colorKey = key
  local x, y
  if g.gradient then
    x, y = WHITE_XY[1], WHITE_XY[2]
  elseif g.xyForRgb[key] then
    x, y = g.xyForRgb[key][1], g.xyForRgb[key][2]
  else
    x, y = RGBtoXY(g.rgb[1], g.rgb[2], g.rgb[3])
  end
  C4:SendToProxy(PROXY, "LIGHT_COLOR_CHANGED", {
    LIGHT_COLOR_CURRENT_X = x, LIGHT_COLOR_CURRENT_Y = y, LIGHT_COLOR_CURRENT_COLOR_MODE = 0,
  })
  dbg("-> proxy color #%s (%.4f, %.4f)", key, x, y)
end

local function report(force)
  local lvl = currentLevel()
  if force or lvl ~= g.level then
    g.level = lvl
    C4:SendToProxy(PROXY, "LIGHT_BRIGHTNESS_CHANGED", { LIGHT_BRIGHTNESS_CURRENT = lvl })
    dbg("-> proxy level %d", lvl)
  end
  reportColor(force)
  sendExtrasState(force)

  C4:SetVariable("POWER", g.power and "1" or "0")
  C4:SetVariable("BRIGHTNESS", tostring(round(g.brightness)))
  C4:SetVariable("VOLUME", tostring(round(g.volume)))
  C4:SetVariable("SOUND", g.sound)
  C4:UpdateProperty("Power", g.power and "On" or "Off")
  C4:UpdateProperty("Brightness", tostring(round(g.brightness)) .. "%")
  C4:UpdateProperty("Color", g.gradient and "gradient" or ("#" .. hex(g.rgb[1], g.rgb[2], g.rgb[3])))
  C4:UpdateProperty("Volume", tostring(round(g.volume)) .. "%")
  C4:UpdateProperty("Sound", soundLabel(g.sound))
end

-- Bridge returns one state object, or {name = state|error} for "all"/lists.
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

  -- Multi-device: on if any is on; show the first powered unit's settings.
  local pick = states[1]
  local anyOn = false
  for _, s in ipairs(states) do
    if s.power then anyOn = true; if not pick.power then pick = s end end
  end

  g.power = anyOn
  if not g.pendingLvl then g.brightness = tonumber(pick.brightness_pct) or 0 end
  if g.power and g.brightness > 1 then g.lastLit = round(g.brightness) end
  if not g.pendingVol then g.volume = tonumber(pick.volume_pct) or 0 end
  g.rgb = { tonumber(pick.red) or 0, tonumber(pick.green) or 0, tonumber(pick.blue) or 0 }
  g.gradient = pick.gradient == true
  g.sound = tostring(pick.sound or "none")

  setOnline(true)
  report(false)
  if #errs > 0 then setStatus("Partial: unreachable " .. table.concat(errs, ", "))
  else setStatus("Online") end
  C4:UpdateProperty("Last Update", os.date("%Y-%m-%d %H:%M:%S"))
end

-------------------------------------------------------------------------------
-- HTTP to bridge
-------------------------------------------------------------------------------

local function baseUrl()
  local ip, port = trim(Properties["Bridge IP Address"]), trim(Properties["Bridge Port"])
  if ip == "" then return nil end
  return "http://" .. ip .. ":" .. (port ~= "" and port or "8080")
end

local function deviceTarget()
  local d = trim(Properties["Hatch Device Name"])
  return urlEncodePath((d ~= "" and d or "all"):lower())
end

local function onResponse(path, data, code, err, onDone)
  code = tonumber(code) or 0
  dbg("<- %s %d %s", path, code, tostring(err or ""))
  if (err and err ~= "") or code == 0 then
    setOnline(false)
    setStatus("Bridge unreachable: " .. tostring(err or "no response"))
  else
    local ok, body = pcall(C4.JsonDecode, C4, data or "")
    if not ok then body = nil end
    if code == 200 then
      applyState(body)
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
  -- Extras UIs revert a change unless they get a state notify back; always answer.
  if onDone then onDone() end
end

local function request(method, path, bodyTbl, onDone)
  local base = baseUrl()
  if not base then setStatus("Set Bridge IP Address"); if onDone then onDone() end; return end
  local url = base .. "/" .. deviceTarget() .. path
  local headers = { ["Authorization"] = "Bearer " .. trim(Properties["API Token"]) }
  dbg("-> %s %s %s", method, url, bodyTbl and C4:JsonEncode(bodyTbl) or "")
  local cb = function(_t, data, code, _h, err) onResponse(path, data, code, err, onDone) end
  if method == "GET" then
    C4:urlGet(url, headers, false, cb)
  else
    headers["Content-Type"] = "application/json"
    C4:urlPost(url, bodyTbl and C4:JsonEncode(bodyTbl) or "", headers, false, cb)
  end
end

-------------------------------------------------------------------------------
-- actions
-------------------------------------------------------------------------------

local function turnOn(level)
  local scene = trim(Properties["On Scene"])
  if not g.power and scene ~= "" and not level then
    request("POST", "/scene/" .. urlEncodePath(scene))
    g.power = true
    report(false)
    return
  end
  local body = { power = true }
  if level then body.brightness = level; g.brightness = level end
  local onVol = tonumber(Properties["On Volume"]) or 0
  if not g.power and onVol > 0 then body.volume = onVol; g.volume = onVol end
  request("POST", "/state", body)
  g.power = true
  report(false)
end

local function turnOff()
  g.lvlTimer = cancel(g.lvlTimer); g.pendingLvl = nil
  request("POST", "/power/off")
  g.power = false
  report(false)
end

local function toggle() if g.power then turnOff() else turnOn(nil) end end

-- Brightness target from slider / keypad / scenes. 0 = off.
local function setLevel(lvl)
  lvl = clamp(lvl, 0, 100)
  if lvl <= 0 then turnOff(); return end
  lvl = round(lvl)
  if not g.power and not g.pendingLvl then
    -- Coming from off: act now (no debounce) so On feels instant.
    -- A sound-only session reports 1%, which the proxy may remember as the
    -- "previous" On level; restore the last real brightness instead.
    if lvl == 1 and (g.lastLit or 0) > 1 then lvl = g.lastLit end
    turnOn(lvl)
    return
  end
  g.pendingLvl = lvl
  g.brightness, g.power = lvl, true
  report(false)
  g.lvlTimer = cancel(g.lvlTimer)
  g.lvlTimer = C4:SetTimer(250, function()
    g.lvlTimer = nil
    local v = g.pendingLvl; g.pendingLvl = nil
    if v then request("POST", "/state", { power = true, brightness = v }) end
  end)
end

local function setColorXY(x, y)
  x, y = tonumber(x), tonumber(y)
  if not x or not y then return end
  local r, gg, b = XYtoRGB(x, y)
  local key = hex(r, gg, b)
  g.xyForRgb[key] = { x, y }
  g.rgb, g.gradient = { r, gg, b }, false
  C4:SendToProxy(PROXY, "LIGHT_COLOR_CHANGING", {
    LIGHT_COLOR_TARGET_X = x, LIGHT_COLOR_TARGET_Y = y, LIGHT_COLOR_TARGET_COLOR_MODE = 0,
  })
  request("POST", "/color/" .. key)
end

local function setVolume(pct, onDone)
  pct = round(clamp(pct, 0, 100))
  g.pendingVol, g.volume = pct, pct
  g.volTimer = cancel(g.volTimer)
  g.volTimer = C4:SetTimer(200, function()
    g.volTimer = nil
    local v = g.pendingVol; g.pendingVol = nil
    if v then request("POST", "/volume/" .. v, nil, function() sendExtrasState(true); if onDone then onDone() end end) end
  end)
end

local function setSound(name, onDone)
  name = trim(name):lower():gsub("%s+", "")
  if name == "" then if onDone then onDone() end return end
  g.sound = name
  request("POST", "/sound/" .. urlEncodePath(name), nil, function() sendExtrasState(true); if onDone then onDone() end end)
end

local function step(name, def) return clamp(tonumber(Properties[name]) or def, 1, 50) end
local function volumeUp()   setVolume(g.volume + step("Volume Step", 10)) end
local function volumeDown() setVolume(g.volume - step("Volume Step", 10)) end
local function brightUp()   setLevel((g.power and g.brightness or 0) + step("Brightness Step", 10)) end
local function brightDown()
  if not g.power then return end
  setLevel(math.max(1, g.brightness - step("Brightness Step", 10)))  -- hold-down never powers off
end

local function refresh(onDone)
  local live = Properties["Poll Mode"] == "Live (uses Bluetooth)"
  request("GET", live and "/status" or "/status?cached=true", nil, onDone)
end

local function startPolling()
  g.pollTimer = cancel(g.pollTimer)
  local secs = tonumber(Properties["Poll Interval (sec)"]) or 30
  if secs > 0 then g.pollTimer = C4:SetTimer(secs * 1000, function() refresh() end, true) end
end

-------------------------------------------------------------------------------
-- keypad buttons (BUTTON_ID 0=top 1=bottom 2=toggle; ACTION 0=release-hold 1=press 2=release-click)
-------------------------------------------------------------------------------

local function stopHold()
  g.holdTimer = cancel(g.holdTimer); g.holdRepeat = cancel(g.holdRepeat)
  local was = g.holding; g.holding = false
  return was
end

local function buttonAction(id, action)
  id, action = tonumber(id), tonumber(action)
  if action == 1 then
    stopHold()
    local f = (id == 0 and brightUp) or (id == 1 and brightDown) or nil
    if f then
      g.holdTimer = C4:SetTimer(500, function()
        g.holding = true; f()
        g.holdRepeat = C4:SetTimer(400, f, true)
      end)
    end
  elseif action == 0 then
    stopHold()
  elseif action == 2 then
    if not stopHold() then
      if id == 0 then turnOn(nil) elseif id == 1 then turnOff() else toggle() end
    end
  end
end

-------------------------------------------------------------------------------
-- Control4 entry points
-------------------------------------------------------------------------------

function ReceivedFromProxy(idBinding, strCommand, tParams)
  tParams = tParams or {}
  dbg("proxy cmd %s", strCommand)

  if strCommand == "SET_BRIGHTNESS_TARGET" then
    setLevel(tParams.LIGHT_BRIGHTNESS_TARGET or tParams.LEVEL)
  elseif strCommand == "SET_LEVEL" or strCommand == "RAMP_TO_LEVEL" then
    setLevel(tParams.LEVEL)
  elseif strCommand == "ON" or strCommand == "DYNAMIC_ON" then
    turnOn(nil)
  elseif strCommand == "OFF" or strCommand == "DYNAMIC_OFF" then
    turnOff()
  elseif strCommand == "TOGGLE" then
    toggle()

  elseif strCommand == "SET_COLOR_TARGET" then
    if tParams.LIGHT_COLOR_TARGET_X and tParams.LIGHT_COLOR_TARGET_Y then
      setColorXY(tParams.LIGHT_COLOR_TARGET_X, tParams.LIGHT_COLOR_TARGET_Y)
    else
      dbg("SET_COLOR_TARGET without X/Y (preset %s) ignored", tostring(tParams.LIGHT_COLOR_TARGET_PRESET_ID))
    end

  elseif strCommand == "BUTTON_ACTION" then
    buttonAction(tParams.BUTTON_ID, tParams.ACTION)
    C4:SendToProxy(PROXY, "BUTTON_ACTION", { BUTTON_ID = tParams.BUTTON_ID, ACTION = tParams.ACTION })
  elseif strCommand == "DO_CLICK" then buttonAction(tParams.BUTTON_ID, 2)
  elseif strCommand == "DO_PUSH" then buttonAction(tParams.BUTTON_ID, 1)
  elseif strCommand == "DO_RELEASE" then buttonAction(tParams.BUTTON_ID, 0)

  -- Extras
  elseif strCommand == "HATCH_SET_VOLUME" then
    setVolume(tParams.value or tParams.VALUE)
  elseif strCommand == "HATCH_SET_SOUND" then
    setSound(tParams.value or tParams.VALUE)
  elseif strCommand == "GET_EXTRAS_SETUP" then
    sendExtrasSetup()
  elseif strCommand == "GET_EXTRAS_STATE" then
    sendExtrasState(true)

  elseif strCommand == "GET_CONNECTED_STATE" or strCommand == "REFRESH" then
    refresh()
  end
end

function ExecuteCommand(strCommand, tParams)
  tParams = tParams or {}
  if strCommand == "LUA_ACTION" then
    local a = tParams.ACTION
    if a == "TEST" then setStatus("Testing..."); refresh()
    elseif a == "IDENTIFY" then request("POST", "/identify")
    elseif a == "REFRESH" then refresh()
    end
    return
  end
  dbg("program cmd %s", strCommand)
  if strCommand == "TURN_ON" then turnOn(nil)
  elseif strCommand == "TURN_OFF" then turnOff()
  elseif strCommand == "TOGGLE" then toggle()
  elseif strCommand == "VOLUME_UP" then volumeUp()
  elseif strCommand == "VOLUME_DOWN" then volumeDown()
  elseif strCommand == "SET_VOLUME" then setVolume(tParams["Volume"])
  elseif strCommand == "SET_BRIGHTNESS" then setLevel(tParams["Brightness"])
  elseif strCommand == "SET_COLOR" then
    local c = trim(tParams["Color"]):gsub("^#", ""):lower()
    if c == "gradient" or c:match("^%x%x%x%x%x%x$") then request("POST", "/color/" .. c) end
  elseif strCommand == "PLAY_SOUND" then setSound(tParams["Sound"])
  elseif strCommand == "RUN_SCENE" then
    local s = trim(tParams["Scene"])
    if s ~= "" then request("POST", "/scene/" .. urlEncodePath(s)) end
  elseif strCommand == "IDENTIFY" then request("POST", "/identify")
  elseif strCommand == "REFRESH" then refresh()
  end
end

function OnPropertyChanged(strProperty)
  dbg("property %s = %s", strProperty, tostring(Properties[strProperty]))
  if strProperty == "Poll Interval (sec)" then
    startPolling()
  elseif strProperty == "Bridge IP Address" or strProperty == "Bridge Port"
      or strProperty == "API Token" or strProperty == "Hatch Device Name"
      or strProperty == "Poll Mode" then
    g.online = nil
    refresh()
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
  sendExtrasSetup()
  report(true)
  startPolling()
  refresh()
end

function OnDriverDestroyed()
  g.pollTimer = cancel(g.pollTimer)
  g.lvlTimer = cancel(g.lvlTimer)
  g.volTimer = cancel(g.volTimer)
  stopHold()
end
