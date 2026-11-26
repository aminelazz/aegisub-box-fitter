--[[
    Box Fitter — Aegisub Automation 4 Lua Macro
    Automatically formats, wraps, and resizes a subtitle line to fit cleanly
    inside a user-defined rectangular \clip(x1, y1, x2, y2) bounding box.

    Workflow:
      1. Select a dialogue or sign line in Aegisub.
      2. Draw a rectangular \clip(x1, y1, x2, y2) bounding box around the target area.
      3. Run Automation -> Box Fitter.
]]

script_name = "Box Fitter"
script_description = "Automatically formats, wraps, and resizes a subtitle line to fit inside a rectangular \\clip bounding box"
script_author = "Box Fitter"
script_version = "1.0.0"

local STRATEGY_ITEMS = {
    "Balanced Lines (Equal Widths)",
    "Max Fill (Maximize Font Size)",
    "No New Breaks (Only Resize Font)",
}

-- ---------------------------------------------------------------------------
-- Lightweight JSON parser & encoder (fallback when Aegisub's json is absent)
-- ---------------------------------------------------------------------------
local json_decode, json_encode
do
    local ok, mod = pcall(require, "json")
    if ok and mod and type(mod.decode) == "function" then
        json_decode = mod.decode
    end
    if ok and mod and type(mod.encode) == "function" then
        json_encode = mod.encode
    end

    if not json_decode then
        local function skip_ws(s, i)
            local _, j = s:find("^[ \t\r\n]*", i)
            return j + 1
        end

        local parse_value

        local function parse_string(s, i)
            i = i + 1 -- skip opening quote
            local out = {}
            while i <= #s do
                local c = s:sub(i, i)
                if c == '"' then
                    return table.concat(out), i + 1
                elseif c == "\\" then
                    local nxt = s:sub(i + 1, i + 1)
                    if nxt == '"' or nxt == "\\" or nxt == "/" then
                        table.insert(out, nxt)
                        i = i + 2
                    elseif nxt == "n" then
                        table.insert(out, "\n")
                        i = i + 2
                    elseif nxt == "r" then
                        table.insert(out, "\r")
                        i = i + 2
                    elseif nxt == "t" then
                        table.insert(out, "\t")
                        i = i + 2
                    elseif nxt == "b" then
                        table.insert(out, "\b")
                        i = i + 2
                    elseif nxt == "f" then
                        table.insert(out, "\f")
                        i = i + 2
                    elseif nxt == "u" then
                        local hex = s:sub(i + 2, i + 5)
                        local cp = tonumber(hex, 16) or 32
                        if cp < 128 then
                            table.insert(out, string.char(cp))
                        elseif cp < 2048 then
                            table.insert(out, string.char(
                                192 + math.floor(cp / 64),
                                128 + (cp % 64)
                            ))
                        else
                            table.insert(out, string.char(
                                224 + math.floor(cp / 4096),
                                128 + (math.floor(cp / 64) % 64),
                                128 + (cp % 64)
                            ))
                        end
                        i = i + 6
                    else
                        table.insert(out, nxt)
                        i = i + 2
                    end
                else
                    table.insert(out, c)
                    i = i + 1
                end
            end
            error("Unterminated JSON string")
        end

        local function parse_number(s, i)
            local _, j, num_str = s:find("^(-?%d+%.?%d*[eE]?[+-]?%d*)", i)
            if not num_str then
                error("Invalid JSON number at position " .. i)
            end
            return tonumber(num_str), j + 1
        end

        local function parse_array(s, i)
            i = skip_ws(s, i + 1)
            local arr = {}
            if s:sub(i, i) == "]" then
                return arr, i + 1
            end
            while true do
                local val
                val, i = parse_value(s, i)
                table.insert(arr, val)
                i = skip_ws(s, i)
                local c = s:sub(i, i)
                if c == "]" then
                    return arr, i + 1
                elseif c == "," then
                    i = skip_ws(s, i + 1)
                else
                    error("Expected ',' or ']' in JSON array at " .. i)
                end
            end
        end

        local function parse_object(s, i)
            i = skip_ws(s, i + 1)
            local obj = {}
            if s:sub(i, i) == "}" then
                return obj, i + 1
            end
            while true do
                if s:sub(i, i) ~= '"' then
                    error("Expected string key in JSON object at " .. i)
                end
                local key
                key, i = parse_string(s, i)
                i = skip_ws(s, i)
                if s:sub(i, i) ~= ":" then
                    error("Expected ':' after JSON key at " .. i)
                end
                i = skip_ws(s, i + 1)
                local val
                val, i = parse_value(s, i)
                obj[key] = val
                i = skip_ws(s, i)
                local c = s:sub(i, i)
                if c == "}" then
                    return obj, i + 1
                elseif c == "," then
                    i = skip_ws(s, i + 1)
                else
                    error("Expected ',' or '}' in JSON object at " .. i)
                end
            end
        end

        parse_value = function(s, i)
            i = skip_ws(s, i)
            local c = s:sub(i, i)
            if c == '"' then
                return parse_string(s, i)
            elseif c == "{" then
                return parse_object(s, i)
            elseif c == "[" then
                return parse_array(s, i)
            elseif s:sub(i, i + 3) == "true" then
                return true, i + 4
            elseif s:sub(i, i + 4) == "false" then
                return false, i + 5
            elseif s:sub(i, i + 3) == "null" then
                return nil, i + 4
            else
                return parse_number(s, i)
            end
        end

        json_decode = function(str)
            local val = parse_value(str, 1)
            return val
        end
    end

    if not json_encode then
        local function escape_str(s)
            local replacements = {
                ['\\'] = '\\\\',
                ['"']  = '\\"',
                ['\b'] = '\\b',
                ['\f'] = '\\f',
                ['\n'] = '\\n',
                ['\r'] = '\\r',
                ['\t'] = '\\t',
            }
            return '"' .. s:gsub('[\\"\b\f\n\r\t%c]', function(c)
                return replacements[c] or string.format("\\u%04x", string.byte(c))
            end) .. '"'
        end

        local function encode_val(v, indent)
            local t = type(v)
            if v == nil then
                return "null"
            elseif t == "boolean" then
                return v and "true" or "false"
            elseif t == "number" then
                if v ~= v or v == math.huge or v == -math.huge then
                    return "null"
                end
                return tostring(v)
            elseif t == "string" then
                return escape_str(v)
            elseif t == "table" then
                local keys = {}
                local is_array = true
                local max_idx = 0
                for k in pairs(v) do
                    if type(k) == "number" and k >= 1 and math.floor(k) == k then
                        if k > max_idx then max_idx = k end
                    else
                        is_array = false
                    end
                    table.insert(keys, k)
                end
                if is_array and max_idx == #keys then
                    local parts = {}
                    for i = 1, max_idx do
                        table.insert(parts, encode_val(v[i], indent))
                    end
                    return "[" .. table.concat(parts, ", ") .. "]"
                else
                    table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)
                    local pad = string.rep("  ", indent + 1)
                    local close_pad = string.rep("  ", indent)
                    local parts = {}
                    for _, k in ipairs(keys) do
                        table.insert(parts, pad .. escape_str(tostring(k)) .. ": " .. encode_val(v[k], indent + 1))
                    end
                    if #parts == 0 then
                        return "{}"
                    end
                    return "{\n" .. table.concat(parts, ",\n") .. "\n" .. close_pad .. "}"
                end
            else
                error("Cannot JSON-encode type: " .. t)
            end
        end

        json_encode = function(val)
            return encode_val(val, 0)
        end
    end
end

-- ---------------------------------------------------------------------------
-- Helper Utilities
-- ---------------------------------------------------------------------------
local function get_script_dir()
    local info = debug.getinfo(1, "S")
    local src = info and info.source or ""
    if src:sub(1, 1) == "@" then
        src = src:sub(2)
    end
    local dir = src:match("^(.*)[/\\][^/\\]+$")
    return dir or "."
end

local function is_windows()
    return package.config:sub(1, 1) == "\\"
end

local function quote_arg(val)
    local s = tostring(val)
    s = s:gsub('"', '\\"')
    return '"' .. s .. '"'
end

local function trim(s)
    if type(s) ~= "string" then
        return ""
    end
    return (s:gsub("^%s*(.-)%s*$", "%1"))
end

local function is_valid_strategy(val)
    for _, item in ipairs(STRATEGY_ITEMS) do
        if item == val then
            return true
        end
    end
    return false
end

-- ---------------------------------------------------------------------------
-- Persistent Config (?user/config/style_matcher.json)
-- ---------------------------------------------------------------------------
local function get_config_dir()
    if aegisub and type(aegisub.decode_path) == "function" then
        local ok, resolved = pcall(aegisub.decode_path, "?user/config")
        if ok and type(resolved) == "string" and resolved ~= "" and resolved:sub(1, 1) ~= "?" then
            return (resolved:gsub("[/\\]+$", ""))
        end
    end
    if is_windows() then
        local appdata = os.getenv("APPDATA") or os.getenv("USERPROFILE") or "."
        return appdata:gsub("[/\\]+$", "") .. "\\Aegisub\\config"
    else
        local xdg = os.getenv("XDG_CONFIG_HOME")
        if xdg and xdg ~= "" then
            return xdg:gsub("[/\\]+$", "") .. "/aegisub/config"
        end
        local home = os.getenv("HOME") or "."
        return home:gsub("[/\\]+$", "") .. "/.aegisub/config"
    end
end

local function get_config_file_path()
    local sep = is_windows() and "\\" or "/"
    return get_config_dir() .. sep .. "style_matcher.json"
end

local function ensure_dir_exists(dir_path)
    if not dir_path or dir_path == "" then
        return
    end
    local ok_lfs, lfs = pcall(require, "lfs")
    if ok_lfs and lfs and type(lfs.mkdir) == "function" then
        local sep = is_windows() and "\\" or "/"
        local acc = ""
        if dir_path:sub(1, 1) == "/" then
            acc = "/"
        elseif dir_path:match("^%a:[/\\]") then
            acc = dir_path:sub(1, 3)
            dir_path = dir_path:sub(4)
        end
        for part in dir_path:gmatch("[^/\\]+") do
            if acc == "" or acc:sub(-1) == "/" or acc:sub(-1) == "\\" then
                acc = acc .. part
            else
                acc = acc .. sep .. part
            end
            lfs.mkdir(acc)
        end
        return
    end

    if is_windows() then
        os.execute('mkdir "' .. dir_path:gsub('"', '') .. '" >nul 2>&1')
    else
        os.execute("mkdir -p '" .. dir_path:gsub("'", "'\\''") .. "' >/dev/null 2>&1")
    end
end

local function default_settings()
    local sep = is_windows() and "\\" or "/"
    return {
        py_path = get_script_dir() .. sep .. "fit_worker.py",
        padding = 4,
        strategy = STRATEGY_ITEMS[1],
        max_fs = 70,
    }
end

local function sanitize_settings(raw)
    local s = default_settings()
    if type(raw) ~= "table" then
        return s
    end

    local raw_py = raw.box_fitter_py_path
    if type(raw_py) ~= "string" or trim(raw_py) == "" then
        -- Only reuse generic py_path if it does not belong to match_worker.py
        if type(raw.py_path) == "string" and not raw.py_path:lower():match("match_worker%.py$") then
            raw_py = raw.py_path
        end
    end
    if type(raw_py) == "string" then
        local cleaned_path = trim(raw_py):gsub('^"(.*)"$', "%1")
        if cleaned_path ~= "" then
            s.py_path = cleaned_path
        end
    end

    if type(raw.padding) == "number" then
        local p = math.floor(raw.padding + 0.5)
        if p < 0 then p = 0 elseif p > 30 then p = 30 end
        s.padding = p
    end

    if type(raw.strategy) == "string" and is_valid_strategy(raw.strategy) then
        s.strategy = raw.strategy
    end

    if type(raw.max_fs) == "number" then
        local m = math.floor(raw.max_fs + 0.5)
        if m < 10 then m = 10 elseif m > 500 then m = 500 end
        s.max_fs = m
    end

    return s
end

local function read_raw_config_table()
    local path = get_config_file_path()
    local f = io.open(path, "r")
    if not f then
        return {}
    end
    local content = f:read("*a") or ""
    f:close()
    local ok, parsed = pcall(json_decode, content)
    if ok and type(parsed) == "table" then
        return parsed
    end
    return {}
end

local function load_settings()
    local parsed = read_raw_config_table()
    return sanitize_settings(parsed)
end

local function save_settings(settings)
    local clean = sanitize_settings(settings)
    local existing = read_raw_config_table()

    -- Preserve any unrelated keys in style_matcher.json while storing Box Fitter settings
    existing.py_path = clean.py_path
    existing.box_fitter_py_path = clean.py_path
    existing.padding = clean.padding
    existing.strategy = clean.strategy
    existing.max_fs = clean.max_fs

    local path = get_config_file_path()
    local f = io.open(path, "w")
    if not f then
        ensure_dir_exists(get_config_dir())
        f = io.open(path, "w")
    end
    if not f then
        return false
    end

    local ok, encoded = pcall(json_encode, existing)
    if ok and type(encoded) == "string" then
        f:write(encoded .. "\n")
    end
    f:close()
    return ok
end

-- ---------------------------------------------------------------------------
-- Subtitle & Tag Parsing Helpers
-- ---------------------------------------------------------------------------
local function get_play_res(subtitles)
    local res_x, res_y = 0, 0
    for i = 1, #subtitles do
        local item = subtitles[i]
        if item.class == "info" then
            if item.key == "PlayResX" then
                res_x = tonumber(item.value) or 0
            elseif item.key == "PlayResY" then
                res_y = tonumber(item.value) or 0
            end
        elseif item.class == "dialogue" then
            break
        end
    end
    if (res_x <= 0 or res_y <= 0) and aegisub and type(aegisub.video_size) == "function" then
        local vw, vh = aegisub.video_size()
        if res_x <= 0 and vw and vw > 0 then res_x = vw end
        if res_y <= 0 and vh and vh > 0 then res_y = vh end
    end
    if res_x <= 0 then res_x = 1920 end
    if res_y <= 0 then res_y = 1080 end
    return res_x, res_y
end

local function find_style_props(subtitles, style_name)
    local props = {
        fontname = "Arial",
        bold = false,
        italic = false,
    }
    local target = style_name or "Default"
    local first_style = nil

    for i = 1, #subtitles do
        local item = subtitles[i]
        if item.class == "style" then
            if not first_style then
                first_style = item
            end
            if item.name == target then
                props.fontname = item.fontname or "Arial"
                props.bold = (item.bold == true or item.bold == -1 or item.bold == 1)
                props.italic = (item.italic == true or item.italic == -1 or item.italic == 1)
                return props
            end
        elseif item.class == "dialogue" then
            break
        end
    end

    if first_style then
        props.fontname = first_style.fontname or "Arial"
        props.bold = (first_style.bold == true or first_style.bold == -1 or first_style.bold == 1)
        props.italic = (first_style.italic == true or first_style.italic == -1 or first_style.italic == 1)
    end
    return props
end

--- Extract rectangular \clip(x1, y1, x2, y2) or \iclip(x1, y1, x2, y2) coordinates.
local function extract_rect_clip(text)
    if not text or text == "" then
        return nil
    end
    for block in text:gmatch("{([^}]*)}") do
        local x1, y1, x2, y2 = block:match(
            "\\i?clip%(%s*(-?%d+%.?%d*)%s*,%s*(-?%d+%.?%d*)%s*,%s*(-?%d+%.?%d*)%s*,%s*(-?%d+%.?%d*)%s*%)"
        )
        if x1 and y1 and x2 and y2 then
            return tonumber(x1), tonumber(y1), tonumber(x2), tonumber(y2)
        end
    end
    return nil
end

--- Return the contiguous leading {...} override blocks at the start of text.
local function extract_leading_blocks(text)
    if type(text) ~= "string" or text == "" then
        return ""
    end
    local pos = 1
    while text:sub(pos, pos) == "{" do
        local close_pos = text:find("}", pos + 1, true)
        if not close_pos then
            break
        end
        pos = close_pos + 1
    end
    return text:sub(1, pos - 1)
end

--- Extract active font name (\fn), bold (\b), and italic (\i) from leading tags + style.
local function extract_font_state(text, style_props)
    local font_name = style_props.fontname or "Arial"
    local bold = style_props.bold or false
    local italic = style_props.italic or false

    -- Inspect leading override blocks first; fall back to any override in line if needed
    local leading = extract_leading_blocks(text)
    local inspect_str = leading ~= "" and leading or text

    for block in inspect_str:gmatch("{([^}]*)}") do
        for fn in block:gmatch("\\fn([^\\}]+)") do
            local trimmed_fn = trim(fn)
            if trimmed_fn ~= "" then
                font_name = trimmed_fn
            end
        end
        for bval in block:gmatch("\\b(%d+)") do
            local n = tonumber(bval) or 0
            bold = (n == 1 or n >= 600)
        end
        for ival in block:gmatch("\\i(%d+)") do
            local n = tonumber(ival) or 0
            italic = (n == 1)
        end
    end

    return font_name, bold, italic
end

--- Strip old \fs, \q, and \N/\n tags, and split leading line-level override blocks
--- from the body text (which still retains any inline formatting tags).
local function prepare_line_for_fitting(text)
    local cleaned = text:gsub("{([^}]*)}", function(inner)
        inner = inner:gsub("\\fs%d*%.?%d*", "")
        inner = inner:gsub("\\q%d+", "")
        if inner == "" then
            return ""
        end
        return "{" .. inner .. "}"
    end)

    cleaned = cleaned:gsub("\\[Nn]", " ")

    local leading_tags = extract_leading_blocks(cleaned)
    local body_text = cleaned:sub(#leading_tags + 1)
    body_text = trim(body_text)

    return leading_tags, body_text
end

-- ---------------------------------------------------------------------------
-- Temp Payload & Worker Execution
-- ---------------------------------------------------------------------------
local function get_temp_json_path()
    local dir
    if aegisub and type(aegisub.decode_path) == "function" then
        local ok, resolved = pcall(aegisub.decode_path, "?temp")
        if ok and type(resolved) == "string" and resolved ~= "" and resolved:sub(1, 1) ~= "?" then
            dir = resolved:gsub("[/\\]+$", "")
        end
    end
    if not dir or dir == "" then
        if is_windows() then
            dir = (os.getenv("TEMP") or os.getenv("TMP") or get_script_dir()):gsub("[/\\]+$", "")
        else
            dir = (os.getenv("TMPDIR") or "/tmp"):gsub("[/\\]+$", "")
        end
    end
    local sep = is_windows() and "\\" or "/"
    math.randomseed(os.time() + math.floor((os.clock() or 0) * 10000))
    return string.format("%s%sbox_fitter_%d_%d.json", dir, sep, os.time(), math.random(10000, 99999))
end

local function build_worker_command(py_path, payload_path)
    local py_exe = is_windows() and "python" or "python3"
    local cmd = table.concat({
        py_exe,
        quote_arg(py_path),
        "--payload-file",
        quote_arg(payload_path),
    }, " ")

    if is_windows() then
        return '"' .. cmd .. ' 2>&1"'
    else
        return cmd .. " 2>&1"
    end
end

-- ---------------------------------------------------------------------------
-- GUI Dialog & Main Entrypoint
-- ---------------------------------------------------------------------------
local function split_dir_file(filepath)
    if type(filepath) ~= "string" or filepath == "" then
        return get_script_dir(), "fit_worker.py"
    end
    local dir, file = filepath:match("^(.*)[/\\]([^/\\]+)$")
    if dir and file then
        return (dir ~= "" and dir or "."), file
    end
    return get_script_dir(), filepath
end

local function show_dialog(initial_settings)
    local current = sanitize_settings(initial_settings)

    while true do
        local dialog_config = {
            { class = "label",    x = 0, y = 0, width = 1, height = 1, label = "Python Worker (.py):" },
            { class = "edit",     name = "py_path",  x = 1, y = 0, width = 2, height = 1, text = current.py_path },
            { class = "label",    x = 0, y = 1, width = 1, height = 1, label = "Padding (px):" },
            { class = "intedit",  name = "padding",  x = 1, y = 1, width = 2, height = 1, value = current.padding, min = 0, max = 30 },
            { class = "label",    x = 0, y = 2, width = 1, height = 1, label = "Line-Break Strategy:" },
            { class = "dropdown", name = "strategy", x = 1, y = 2, width = 2, height = 1, items = STRATEGY_ITEMS, value = current.strategy },
            { class = "label",    x = 0, y = 3, width = 1, height = 1, label = "Max Font Size Limit:" },
            { class = "intedit",  name = "max_fs",   x = 1, y = 3, width = 2, height = 1, value = current.max_fs, min = 10, max = 500 },
        }
        local buttons = { "Fit to Box", "Choose .py...", "Cancel" }
        local pressed, results = aegisub.dialog.display(dialog_config, buttons, { ok = "Fit to Box", cancel = "Cancel" })

        if pressed == "Choose .py..." then
            current = sanitize_settings(results)
            local default_dir, default_file = split_dir_file(current.py_path)
            local picked = aegisub.dialog.open(
                "Select Python Worker Script (fit_worker.py)",
                default_file,
                default_dir,
                "Python Scripts (*.py)|*.py|All Files (*.*)|*.*",
                false,
                true
            )
            if picked and picked ~= "" then
                current.py_path = picked
                save_settings(current)
            end
        elseif pressed == "Fit to Box" then
            local final_opts = sanitize_settings(results)
            save_settings(final_opts)
            return final_opts
        else
            return nil
        end
    end
end

function run_box_fitter(subtitles, selected_lines, active_line)
    local settings = load_settings()

    local target_idx = active_line or (selected_lines and selected_lines[1])
    if not target_idx or not subtitles[target_idx] then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Please select an active subtitle line." } },
            { "OK" }
        )
        return
    end

    local line = subtitles[target_idx]
    local x1, y1, x2, y2 = extract_rect_clip(line.text)
    if not x1 then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "No rectangular \\clip(x1, y1, x2, y2) found on the active line.\nDraw a rectangular clip box around the target region first." } },
            { "OK" }
        )
        return
    end

    local opts = show_dialog(settings)
    if not opts then
        return
    end

    local py_check = io.open(opts.py_path, "r")
    if not py_check then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Python worker script not found:\n" .. tostring(opts.py_path) } },
            { "OK" }
        )
        return
    end
    py_check:close()

    local playresx, playresy = get_play_res(subtitles)
    local style_props = find_style_props(subtitles, line.style)
    local font_name, bold, italic = extract_font_state(line.text, style_props)
    local leading_tags, body_text = prepare_line_for_fitting(line.text)

    if body_text == "" then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "The active line contains no text to fit." } },
            { "OK" }
        )
        return
    end

    local payload_path = get_temp_json_path()
    local payload_f = io.open(payload_path, "w")
    if not payload_f then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Failed to write temporary payload file:\n" .. payload_path } },
            { "OK" }
        )
        return
    end

    local payload_json = json_encode({
        text = body_text,
        font_name = font_name,
        bold = bold,
        italic = italic,
        playresx = playresx,
        playresy = playresy,
        x1 = x1,
        y1 = y1,
        x2 = x2,
        y2 = y2,
        padding = opts.padding,
        strategy = opts.strategy,
        max_fs = opts.max_fs,
        min_fs = 10,
    })
    payload_f:write(payload_json)
    payload_f:close()

    local cmd = build_worker_command(opts.py_path, payload_path)
    local pipe = io.popen(cmd, "r")
    if not pipe then
        os.remove(payload_path)
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Failed to execute fit_worker.py via io.popen()." } },
            { "OK" }
        )
        return
    end

    local raw_out = pipe:read("*a") or ""
    pipe:close()
    os.remove(payload_path)

    local json_line = raw_out:match("({.*})")
    if not json_line then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Worker returned unexpected output:\n" .. raw_out } },
            { "OK" }
        )
        return
    end

    local ok, data = pcall(json_decode, json_line)
    if not ok or type(data) ~= "table" then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Failed to parse JSON output:\n" .. json_line } },
            { "OK" }
        )
        return
    end

    if not data.ok then
        aegisub.dialog.display(
            { { class = "label", x = 0, y = 0, label = "Box Fitter error:\n" .. tostring(data.error or "Unknown error") } },
            { "OK" }
        )
        return
    end

    local final_fs = math.floor(tonumber(data.font_size) or 10)
    local wrapped = tostring(data.wrapped_text or body_text)
    line.text = string.format("{\\fs%d}%s%s", final_fs, leading_tags, wrapped)
    subtitles[target_idx] = line

    aegisub.set_undo_point(script_name)
end

local function validate_box_fitter(subtitles, selected_lines, active_line)
    local target_idx = active_line or (selected_lines and selected_lines[1])
    return target_idx ~= nil and subtitles[target_idx] ~= nil
end

aegisub.register_macro(": RW Scripts :/" .. script_name, script_description, run_box_fitter, validate_box_fitter)
