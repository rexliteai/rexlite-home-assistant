# 影音設備：擴大機、HDMI 切換器、投影機

沒有網路控制的擴大機與 HDMI 切換器，由主機的序列埠或網路序列伺服器控制；投影機走區網或 RS-232。每一台成為一個 Home Assistant `media_player`（擴大機的 Zone 2、Zone 3 各一個），有電源、音量、靜音與輸入。

## 支援的設備

| 品牌 | 協議 | 出廠鮑率 | 狀態 |
| --- | --- | --- | --- |
| Onkyo／Integra／Pioneer | ISCP | 9600 8N1 | 設備會回報 |
| Denon／Marantz | Denon AVR control protocol | 9600 8N1 | 設備會回報 |
| YAMAHA | YNCA | 9600 8N1 | 設備會回報 |
| ATEN VS481B（HDMI 切換器） | ATEN 文字指令 | 19200 8N1 | 設備會回報 |
| 其他 | 說明書上的指令 | 自行填寫 | 不回報，記住上次送出的狀態 |

## 投影機

| 品牌 | 區網（依序嘗試） | RS-232 | 音量 | 輸入 |
| --- | --- | --- | --- | --- |
| EPSON | ESC/VP.net（TCP 3629）→ PJLink | ESC/VP21，9600 8N1 | 數值 | 投影機自己的名稱；較舊的機型不提供，用常見輸入 |
| BenQ | PJLink → 相同指令（TCP 8000） | 依投影機選單的鮑率自動找，115200 先試 | 加、減 | 常見輸入，投影機說沒有的就不再列出 |
| Optoma | PJLink → 相同指令（TCP 23） | 9600、19200…自動找 | 加、減 | 常見輸入 |
| 其他 | PJLink Class 1／2（TCP 4352） | – | Class 2 可加、減 | Class 2 用投影機自己的名稱 |

- **EPSON 新機型**：指令通訊預設為「受保護」，不接受 ESC/VP.net。在投影機的網路選單開啟 PJLink 並設定密碼，主機會自動改用 PJLink。
- **待機時也要能開機**：投影機的待機模式要保留網路（EPSON 選單的「待機模式」為「通訊開啟」），否則待機時主機連不到它。
- **密碼**只在投影機要求時才送出。PJLink 只送雜湊值（MD5，新機型用 SHA-256）；ESC/VP.net 依協議送明文。密碼存在主機，平台只會知道有沒有設定。
- **暖機與散熱**：開機後選的輸入會等暖機完成才送出（最多 90 秒）；散熱中不能開機，會直接說明。較舊的 EPSON 在這段時間完全不回應，不會因此顯示離線。
- **靜音**：EPSON 的靜音會連畫面一起關（A/V Mute），這是投影機的設計。其他品牌先只關聲音，不支援才連畫面一起關。
- **掛斷**：PJLink 投影機閒置 30 秒會自行斷線，主機會自動重撥，不算離線。

`rexlite/discovery/scan` 會主動呼叫區網上的投影機，見 [device-discovery.md](device-discovery.md)。

## 接線

- **RS-232**：主機的 COM 埠、USB 轉 RS-232，或網路序列伺服器的 RS-232 埠。一條線接一台設備。
- **RS-485**：USB 轉 RS-485、主機的 RS-485 埠，或網路序列伺服器的 RS-485 埠。
  - 半雙工：一次只有一方送訊號。主機等線路安靜 20 ms 才送出，並忽略自己送出的回音。
  - 「其他」設備可以多台共用同一對線，以設備位址（`{ID}`）區分。上面四種協議沒有位址，一條線只能接一台。
  - RS-232 的擴大機經過 RS-232／RS-485 轉換器時，介面選 RS-485。
- **網路序列伺服器**：設成 TCP Server（raw），序列參數與設備相同。只接受區網 IP。

主機的埠用 Home Assistant 自帶的序列元件開啟（2026 年中以前是 `serial_asyncio_fast`，之後是 `serialx`），不另外安裝套件。已經給 Zigbee、Z-Wave 或其他整合使用的埠不能選。

## 指令 `rexlite/av_serial`

管理員 WebSocket 指令，經 HA MCP → Go core → tunnel 呼叫；不開放任何新連接埠。

| `action` | 參數 | 回傳 |
| --- | --- | --- |
| `options` | – | `brands`（`id`、`label`、`baud`、`custom`、`kind`、`lan`、`serial`）、`ports`（`path`、`label`、`usedBy`、`device`）、`devices` |
| `devices` | – | `devices` |
| `add` | `brand`、`name`、`interface`（`rs232`／`rs485`）、`path` 或 `host`＋`port`、`baud`、`parity`、`address`、`codes` | `device`；設備有回應才會加入 |
| `add`（自訂指令） | 另可帶 `kind`（`receiver`／`tv`／`projector`，預設 `receiver`）：設備自己不會說，加入時決定在 Home Assistant 是擴大機、電視或投影機（`device_class`） | 同上 |
| `add`（投影機走區網） | `brand`、`name`、`interface`＝`lan`、`host`、`password`（選填） | 同上；協議與連接埠由主機自己找，整個過程不超過 50 秒 |
| `update` | `device`（`id`），其餘同 `add`，沒帶的維持原樣 | `device`；新設定連不上時保留舊的 |

投影機接在主機自己的埠又沒帶 `baud` 時，主機依序試該品牌常用的鮑率。經網路序列伺服器時鮑率由伺服器決定，主機只試一次。

移除走 Home Assistant 自己的「移除裝置」（`async_remove_config_entry_device`）。

`device`：`{ id, deviceId, name, brand, model, kind, line, address, codes, zones, inputs, features, assumed, online }`。`kind` 是 `receiver`、`switch`、`projector` 或 `tv`；`line.password` 只有 `true`／`false`。

### 自訂指令 `codes`

```json
{
  "format": "hex",
  "on": "FA {ID} 01 {SUM}",
  "off": "FA {ID} 00 {SUM}",
  "inputs": [{ "name": "MOD", "code": "FA {ID} 11 {SUM}" }]
}
```

- `format`：`text`（`\r` 是 Enter，`\x02` 是一個位元組）或 `hex`。
- `on`、`off`、`up`、`down`、`mute`、`unmute`、`inputs`（最多 16 個）；只填設備有的。只有一個靜音鍵時填 `mute`。
- `{ID}` 是設備位址；`{SUM}`、`{XOR}`、`{CRC}`（Modbus，低位元組在前）是前面所有位元組的檢查碼。

### 錯誤碼

`message` 為可直接顯示的繁體中文。

| `code` | 情況 |
| --- | --- |
| `av_serial_invalid`、`av_serial_code` | 欄位或自訂指令不對 |
| `av_serial_port` | 找不到這個連接埠 |
| `av_serial_port_used` | 連接埠已給別的設備或整合使用 |
| `av_serial_unreachable` | 連不上網路序列伺服器或投影機 |
| `av_serial_password` | 投影機有密碼，或密碼不對 |
| `av_serial_closed` | 投影機在線上，但沒有開啟可用的控制協議（要開啟 PJLink） |
| `av_serial_no_answer` | 線路通，設備沒有回應 |
| `av_serial_refused`、`av_serial_source`、`av_serial_unsupported` | 設備沒有照做，或沒有這個輸入、功能 |
| `av_serial_busy`、`av_serial_limit`、`av_serial_missing`、`av_serial_failed` | 主機還在啟動或投影機散熱中、已有 32 台、找不到這台、其他 |

## 資料

設備存在 `.storage/rexlite_av_serial`（private）。單向設備的上次狀態由 Home Assistant 的 restore state 保存。
