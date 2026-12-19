[![License: GPL v3](https://img.shields.io/badge/License-GPL%20v3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)

# Home NMS

Polls devices on your home network, tails their logs, and shows it all on one dashboard.  Covers printers, switches, wifi APs, WebOS TVs, X-Sense security systems.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env                  # SNMP passwords and community strings
cp config.example.yaml config.yaml    # your devices
.venv/bin/python -m homenms set-password   # create the admin login
.venv/bin/python -m homenms check     # poll everything once and print the results
.venv/bin/python -m homenms           # dashboard on http://127.0.0.1:8080
```

`set-password` asks for a username (`admin` unless you type another) and a password of at least 10
characters, and keeps only a salted hash of it in `auth.json`, next to `config.yaml`. Run it again
to change either; that also logs out every open session, without a restart. Until it has been run,
the Admin page's login screen shows this command instead.

`check Printer` polls just one device, which is the quickest way to debug credentials.
Changes made on the Admin page are live at once. After editing `config.yaml` by hand, restart.

## Where things are kept

Everything stays in the app's folder, next to `config.yaml`:

| File | What's in it |
|---|---|
| `config.yaml` | devices, websites, credentials (by name only), site name and logo setting |
| `.env` | passwords, SNMP keys and community strings, the TV key |
| `auth.json` | the admin username and password hash |
| `homenms.db` | the SQLite database: metrics, logs, traffic, device names and favicons |
| `site-logo` | the logo uploaded on the Admin page |

The database's place is set by `database:` in `config.yaml` (relative to that file, or an absolute
path). It runs in WAL mode, so you'll also see `homenms.db-wal` and `homenms.db-shm` beside it while
the app runs. Metrics are kept for `retention_days` (30) and logs for `log_retention_days` (7) or
`log_max_lines` per log, whichever comes first. To back it up while the app runs, use
`sqlite3 homenms.db ".backup backup.db"` rather than copying the file. Delete it (with the app
stopped) to start afresh; it is recreated on the next start.

## Licence

This software is offered under GPL-3.0-or-later terms.  Use at your own risk - there is no support for this software but if you log an Issue in Github I will try to resolve.


## Pages

- **Home**: the family page, at `/`: a clock, today's calendar, the weather, a photo from the NAS that changes
  every hour, a gauge of the electricity the house is using, and a blinking alarm when anything is down. See *The Home page* below.
- **Nerd Zone**: the dashboard, at `/nerd`. Drag a tile by its handle (or focus the handle and use the arrow keys). Tiles can
  also be widened (logs up to four columns), minimised or hidden. The layout is remembered by each
  browser. Access points and switches share
  the LAN Infrastructure tile, and cameras share the Cameras tile (when there are two or more). The
  devices' logs have a section of their own, under a line below the cards; tiles move within their own section.
  On every page, the site's name at the top left goes back to Home.
- **Network**: a 3D map of how everything connects, from the internet down to each Wi-Fi client, with
  the traffic on every cable. Drag the background to turn it round and look from another side (or use
  the arrow keys, or tick Spin); nearer pieces are bigger, farther ones fainter, and a faint ring marks
  each step down from the internet. Drag any piece with the mouse or a finger and the rest follows on
  springs; let go and it settles back. Pinch or scroll to zoom; Shift-drag, right-drag or two fingers
  move it about. Reset view turns it back to the start. Tap a piece or a link for details and the last
  day's traffic on it. See *The network map* below.
- **Traffic**: a diagram of traffic between the firewall's interfaces, top talkers, and the traffic
  log. Click a band (or an interface) for its hosts, applications and history, and a log line to see
  it as it was sent. A band is as wide at each end as what that side sent, and takes the colour of
  the side that sent more. Interfaces that are down are left out unless they carried traffic.
- **Server**: the computer this app runs on (a Raspberry Pi, say): CPU, memory, temperature, network
  traffic and disks now and over time, its system log, and alerts when a reading goes over a limit you
  set. See *The Server page* below.
- **Admin**: name the site and give it a logo; add, edit, rename, test and delete devices; choose what
  each device's card shows; manage SNMP credentials. Create the login first with
  `.venv/bin/python -m homenms set-password`; the same command changes it later.

A device can have a **web page**, set on the Admin page or as `link:` in `config.yaml`: usually
its own settings page, such as `https://192.168.10.40:5001` for a Synology. Its card then shows a
small link icon by its name, and its details an Open web page button; both open the page in a new
tab. Only `http://` and `https://` addresses are accepted, and `https://` is added if you leave it off.

**Light and dark.** The menu at the left of each page's links picks the colours, separately for each
browser: **Auto** is dark from sunset to sunrise at the site, **Light** and **Dark** stay as they are,
and **Same as device** follows the computer's or phone's own setting. Auto needs the site's place:
set its latitude and longitude under Site on the Admin page. Until then, Auto follows the device. Sunset
is worked out by the app itself, without asking any online service; the menu shows when Auto next
switches. Pages that are open switch by themselves. `/api/sun` tells any page, signed in or not,
whether it's dark and when that changes, but not where the site is.

The Admin page edits `config.yaml`, keeping your comments, and leaves the previous version in
`config.yaml.bak`. Passwords go to `.env` and are never shown again.

## The Home page

The front page is for everyone in the house: the time with today's and tomorrow's calendar beneath, today's weather
and the next few hours and days, a line of advice when it's worth giving one (a frost, snow), and a photo.
Everything else is in the **Nerd Zone**. On a tablet, **Full screen** hides the menus; tap the clock
or use the browser's own gesture to leave it.

**Electricity**, if there's a home battery (Sigenergy): an old ammeter, brass and Bakelite with a
needle hanging from its pivot, for the power the house is using now in kilowatts: the green stretch
of its scale is less than usual, amber about usual, red more than usual. Usual is learned from the last two weeks of
readings: the quietest 40% are green and the busiest 20% red, so the dial suits the house rather than
a national average. Each stretch takes a third of the scale, so the kilowatts aren't evenly spaced,
as on many an old meter. Until there's a day of readings it guesses (0.5 and 1.5 kW).
Under the dial, where the power is coming from now (sun, battery, grid); it updates every 30 seconds.
Beside it, a chart of where the electricity came from and where it went. It shows **yesterday** by
default: a whole day, the same all day, and matching the Sigenergy app's figures for that day. **Today
so far** shows midnight until now instead (in the morning that's mostly the overnight charge). The ⓘ
by its heading says how to read it on hover; click or tap it for a see-through box with the day in a
sentence or two a child could follow: how much the house used, how much of it the sun and battery
covered, whether most of the grid's electricity went into the battery, and anything sold back. Flows
under 1% of the day are left out so the labels stay readable; the Nerd Zone's battery tile shows them
all, a day at a time.

**The alarm**: if any device or website is down, a red pill blinks at the top of the page, such as
"🚨 OCHswitch is down". Each name is a link to its card in the Nerd Zone (or its row on the Websites
page), which flashes when you arrive. Once everything is back it goes quiet by itself and just says "✓ No alarms active". A device that's
merely switched off (a sleeping printer, the TV) doesn't count, and the blinking stops for anyone
whose device asks for reduced motion.

**The calendar**, under the clock: today and tomorrow side by side, like Apple Calendar's day view. On a
wide screen the clock and calendar end level with the photo, and the weather sits beside the electricity.
Whole-day events sit at the top of each day as a bar. Each other event is a tinted block with its
title, its times and how long it lasts ("09:45–10:45 · 1 h"), a little taller the longer it is. Events
that follow straight on from one another touch, and there's a gap where there's free time between them.
A red line marks *now* in whatever's happening; today's events drop off when they end. Only as many
as fit are shown, with "+2 more" for the rest. With more than one calendar, each has its own colour and
its name beside the times. Repeating events, moved or cancelled occurrences and time zones are followed.
Add calendars on the Admin page under *Home page calendars*. Each is read through its private iCal link:

- **Apple (iCloud)**: in the Calendar app, share the calendar and tick *Public Calendar*, then copy
  the `webcal://` link. (On an iPhone: Calendars › ⓘ beside the calendar › Public Calendar › Share Link.)
- **Google**: Google Calendar on the web › the calendar's *Settings and sharing* › *Integrate
  calendar* › *Secret address in iCal format*.

**Test now**, in the calendar's Edit box, reads the link straight away and says what came back: the
HTTP answer (such as `200 OK, text/calendar, 48 KB in 300 ms`), how many events the calendar holds,
what's on today and the next thing after today, or why it couldn't be read (no longer shared, a
sign-in page instead of a calendar, no internet). Leave the link blank to test the one saved.

Anyone who has one of these links can read that calendar (but not change it), so treat it like a
password: it's kept in `.env`, never shown again on the Admin page, and never written to the log. Apple's
public link is unlisted rather than secret, so if that worries you, keep a separate shared
calendar just for the family's plans. Each calendar is read at most every 15 minutes; nothing is sent to it.

**Weather** comes from [Open-Meteo](https://open-meteo.com), which is free and needs no account. It
needs the site's place (latitude and longitude, under Site on the Admin page). The app asks for the
forecast at most every 15 minutes, however many screens are showing it, and sends nothing but the
place, rounded to about a kilometre. Untick *Show the weather* on the Admin page (or set
`site.weather: false`) and nothing is looked up online. Temperatures are in °C and wind in mph.

**Photos** come from a folder on the machine running the app, and its subfolders: JPEG, PNG, GIF
and WebP (HEIC photos are skipped, as most browsers can't show them; an iPhone set to Camera › Formats ›
Most Compatible takes JPEGs instead). For photos on a NAS, mount its shared folder and choose that folder under
*Home page photos* on the Admin page, or in `config.yaml`:

```yaml
slideshow:
  folder: /Volumes/photo/Family   # where the share is mounted
  every: 3600                     # seconds each photo is shown (10 seconds to a week)
```

The photo changes on the hour, and every screen shows the same one. Each photo is shown once, in a
shuffled order, before any repeats. Swipe, or use the arrows or arrow keys, to look at others; at the
next change the page goes back to the shared one. Below each photo is its folder's name and, if the
camera recorded it, when it was taken ("June 2019 · 7 years ago", or "On this day in 2019"). Hidden
files and Synology's own folders (`@eaDir`, `#recycle`) are skipped, and the folder is looked
through again every hour for new photos.

Mounting the share:

- **Mac**: in Finder, Go › Connect to Server, `smb://` and your NAS and share, such as `smb://nas.local/photo`. It appears
  under `/Volumes`. Add it to your Login Items so it comes back after a restart.
- **Linux** (with the service below): give the NAS a user that can only read the photos, then

  ```sh
  sudo apt install cifs-utils
  sudo mkdir -p /mnt/photos
  sudo install -m 600 /dev/null /etc/homenms-nas    # then put in it: username=... and password=...
  echo '//192.168.1.4/photo /mnt/photos cifs credentials=/etc/homenms-nas,ro,uid=homenms,gid=homenms,file_mode=0440,dir_mode=0550,_netdev,x-systemd.automount 0 0' | sudo tee -a /etc/fstab
  sudo systemctl daemon-reload && sudo mount /mnt/photos
  ```

  and choose `/mnt/photos` as the folder.

## Home batteries (Sigenergy)

The `battery` device type reads a Sigenergy system over Modbus TCP: charge, solar, home, battery and
grid power, today's energy, and alarms. It never writes. The installer has to enable Modbus TCP on the
system. For a second inverter or another port, set `sigenergy: {inverter: 2, port: 502}` in the file.

The **Energy** tile shows where each day's energy came from (solar, battery, grid) and where it went
(home, battery, grid); use ‹ › for earlier days, back as far as `retention_days`. The totals are the
battery's own. The split between them comes from the power readings at each poll, shared out the way
the battery prioritises (solar to the home first, then the battery, then the grid); for hours when
the app wasn't running, the same rule is applied to whatever the totals don't otherwise explain.

## LG TVs (webOS)

The `tv` device type is shown as **Off** (grey, no alert) when it isn't answering, rather than down.
The `webos` check reads an LG webOS TV over its local API: on, standby or screen saver, what it's
showing (app, input or live TV channel), model and software. Pair it once, with the TV switched on:

    python -m homenms pair-tv 192.168.10.123

Accept the prompt on the TV with its remote. The key is saved in `.env` as `NMS_LGTV_KEY`; use it as
`webos: {key: '${NMS_LGTV_KEY}'}`. Pairing asks only for permission to read, so the key can't change
anything on the TV. Give the TV a fixed address; if it does change, update `host` (the key still works).

## Cloud-only devices (X-Sense alarm hubs)

Some devices have no local interface at all and talk only to their maker's servers. The `cloud` check
watches the firewall's traffic log for the device's connection to them, and warns when it hasn't been
seen for a while: `cloud: {service: X-Sense, port: 8883, within: 600}` (seconds). For an alarm hub that
matters, as its app stops getting fire and intrusion alerts. It needs a firewall with a traffic log
(`page: traffic`) that logs long sessions while they're open (FortiGate interim logs, the default).
The sensors themselves are only visible through the maker's cloud and app.

## Printers

Two or more printers share one Printers tile. Minimised, it shows just each printer and whether it's
up; restored, it adds the ink levels, pages printed, uptime and the network graph.

SNMP printers show their ink or toner as bars on the card and as one graph in the detail view, with
pages printed per day over the last two weeks. Printers without SNMP, such as Canon SELPHY photo
printers, can use the `ipp` check instead (the printing protocol, port 631): state, problems such
as no paper, supplies where the printer reports them, and the paper loaded. For a printer that
switches itself off when idle, add `sleeps: true` so it shows as off rather than down.

## Cars (and anything else that comes and goes on the Wi-Fi)

A car's Wi-Fi only joins for a few minutes after it is switched on or parked. The `wifi` check
looks for its MAC address in the AirPorts' client lists and the firewall's logs (DHCP and traffic),
and says where it is parked: `there` when it joined the access point named `ap`, `elsewhere` on
any other. When it isn't on the Wi-Fi it shows as off, with where and when it was last seen.

While a car is on an AirPort, the app reads that AirPort's client list every 10 seconds (instead of
once a minute) and records the car's signal strength, until it drops off or for 30 minutes at most.
The car's card shows its last visit to the Wi-Fi as a small graph of the signal, with the visits
before it listed underneath (a week's worth). Driving away, the signal should fade before it goes;
going to sleep on the drive, it should hold steady; coming home, it should start weak and grow.
This is the groundwork for telling "out" from "asleep on the drive": after a few real trips the
pattern can be turned into a guess. The quick reads use their own SNMP session, so they don't get
in the way of the AirPort's usual polls.

```yaml
  - name: Fiat 500e
    type: car
    host: 192.168.10.116
    checks:
      wifi: {mac: 00:00:5e:00:53:01, ap: Garage AirPort, there: On the drive, elsewhere: On the road}
```

A car with the Fiat vendor icon is shown with a picture of a Fiat 500e (`static/cars/fiat-500e.png`:
Stellantis media press photo "Nuova 500 La Prima berlina", background removed), greyed out while
its Wi-Fi isn't connected.

## FRITZ!Box (DSL router)

An AVM FRITZ!Box in front of the firewall is read over TR-064, AVM's interface for apps on the
home network (port 49000; not TR-069, which is the provider's remote management). Make it a device
of type *Router / DSL modem* with the FRITZ!Box check. It sits between the firewall and the
internet on the network map.

- **With no password**, from the status the box shares over UPnP: whether the DSL line is up, its
  sync speeds, internet traffic in and out (everything on the line), and how long it has been
  connected. Needs *Home Network → Network → Network Settings → Transmit status information over
  UPnP* on.
- **With a FRITZ!Box user**: also the line's quality (noise margin and attenuation, down and up), the
  most the line could manage, error counts per check, model, firmware and uptime, and the box's
  **event log**, which appears on the Nerd Zone and Logs pages (lines about failures marked as
  warnings). Needs *Permit access for applications* on (same page), and a user made under
  *System → FRITZ!Box Users → Add User* with only the *FRITZ!Box Settings* right and internet access
  off. On the Admin page add a *Web page password* credential with that user name and password, and
  choose it in the device's FRITZ!Box check. The password is checked with digest login, so it is
  never sent across the network; if the box turns it down, the app stops trying (the box locks out
  repeated wrong logins) until it is saved again.

```yaml
credentials:
  fritz: {version: web, username: homenms, password: "${NMS_FRITZ_PASSWORD}"}
devices:
  - name: FRITZ!Box
    type: router
    host: 192.168.1.1
    checks: {ping: {}, fritzbox: {credential: fritz}}
```

The card shows the sync speeds, noise margins and a traffic graph; the detail view has each pair
(down and up) as one graph, and the error counts together. A line that loses sync raises an alert
on the card.

## Websites

Web pages listed under `websites:` (or added on the Admin page) are checked from here and shown
on the Websites page with their icon, how often they answered over the last 30 days (their
*availability*), how long they took to answer, and up or down. Click one for its availability over
the last day, week and 30 days, and its response times, with the times it was down shaded. A site
whose answers come through Cloudflare (they carry Cloudflare's `CF-Ray` stamp) shows the Cloudflare
cloud by its name. Availability is the share of checks it answered, so it's only as fine as the
checks: one a minute can't see an outage shorter than that. A redirect
counts as up, which suits pages behind a sign-in such as Cloudflare Access; add `expect: 200`
to require the page itself. Certificates running out within 14 days raise a warning.

```yaml
websites:
  - {name: Blog, url: "https://blog.example.com/"}
  - {name: Internal app, url: "https://app.example.com/", expect: 200, poll_interval: 120}
```

## Cloudflare (visitor figures for your domains)

If your sites are behind Cloudflare, the Websites page can show each domain's visitors under the Cloudflare
logo, as Cloudflare counts them. For the last 24 hours it shows:

- requests, visits and data sent
- how much came from Cloudflare's cache, and server errors
- the most viewed pages, countries, answers (200 OK, 404 Not found...)
- security events: what Cloudflare's protection blocked or challenged, with the latest few

There's also a graph of requests and visits per hour over 24 hours, 7 or 30 days. The figures are per domain
(`example.com` covers `www.example.com`, `forum.example.com` and the rest), so they are shown apart from the
list of sites. The app reads them every 5 minutes, read-only, and keeps each hour's figures with the rest of
the history. When first set up it fetches the past month too.

To set it up, make an API token in Cloudflare:

1. Open *My Profile → API Tokens*, choose *Create Token*, then *Create Custom Token*.
2. Give it two permissions: **Zone · Analytics · Read** and **Zone · Zone · Read**.
3. Under *Zone Resources*, include your domains.

Then, under *Cloudflare* on the Admin page, list the domains and paste the token. *Save and read* tries it
straight away and says, for each domain, what it read or what Cloudflare said. Usually that's a permission
the token is missing.

The older Global API Key works too, with the account's email address, but it can change anything in the
account, so a token is safer. Either is kept in `.env`. In `config.yaml`:

```yaml
cloudflare:
  token: ${NMS_CLOUDFLARE_TOKEN}
  domains: [example.com, example.org]
  # email: you@example.com    # only with a Global API Key instead of a token
```

Without Zone · Zone · Read, give each domain's zone ID instead (from its Overview page in Cloudflare):
`domains: [{name: example.com, zone: 0123456789abcdef0123456789abcdef}]`. The token is sent only to
Cloudflare's API, and is never shown or logged. Cloudflare estimates its figures from a sample when a site
is busy. Free plans keep a month of them.

## If an address changes

Devices are found by the `host` you enter, so give each one a fixed address with a DHCP reservation,
or use a host name your DNS keeps up to date. Syslog is matched by sender address in the same way.

## Status

- **Up**: every check passed and nothing needs attention.
- **Warning**: a check failed but another passed, or there is an alert (low toner, paper jam, high CPU...).
- **Down**: every check failed.

## Logs

- **syslog**: point the device's remote logging at this machine, UDP port 5514. Messages are
  matched to a device by sender address; anything else is ignored and noted in the app's output.
  Several devices can share the port: each gets its own window. On a Synology: Log Center >
  Log Sending, UDP, IETF format.
- **ssh**: runs `journalctl -f` or `tail -F` on a server using your normal SSH keys. Passwords are
  not supported. Run `ssh <host>` by hand once first to accept the host key. Lines written while
  disconnected are not fetched later.

## Traffic and system logs (FortiGate)

Traffic logs go to port 5514 and everything else to port 5515. On the FortiGate:

```
config log syslogd setting
    set status enable
    set server <this machine's IP>
    set port 5514
    set mode udp
    set format default
end
config log syslogd filter
    set severity information
    set forward-traffic enable
end
config log syslogd2 setting
    set status enable
    set server <this machine's IP>
    set port 5515
    set mode udp
    set format default
end
config log syslogd2 filter
    set severity information
    set forward-traffic disable
    set local-traffic disable
    set multicast-traffic disable
    set sniffer-traffic disable
end
```

The first server still sends events as well as traffic. That's fine: lines are sorted by what they
are, and a line that arrives on both ports is kept once.

Then set **Log Allowed Traffic: All Sessions** (`set logtraffic all`) on each policy you want counted.
Bytes are counted when the firewall logs them: when a session closes, and periodically for long
ones. Traffic between two devices on the same subnet never crosses the firewall, so it isn't seen.

## Apple AirPorts

The `airport` check reads the base station's Bonjour announcement (network name, channels,
firmware). This machine must be on the same subnet.

802.11n models also list their Wi-Fi clients over SNMP: add an `snmp` check with a v2c credential,
community `public` unless it was changed in an old AirPort Utility. 802.11ac models have no SNMP.
Client names come from the FortiGate's logs, and addresses from those or this machine's ARP table.

## Netgear Plus switches

Models such as the GS908E have no SNMP. The `netgear` check asks them for their model, name and firmware
with Netgear's discovery protocol, which needs no password. 

For port status, speed, traffic and errors, add a `web` credential with the switch's password on the Admin page
and choose it for the check. Every poll then logs in to the switch's web page, reads two pages and logs out.
It changes nothing. Written for the GS908E (firmware 1.7.0.3); other models may lay their pages out differently.
The switch's counters wrap every 4 GB, so at a 60-second interval anything over about 570 Mbps reads low.
Set "Check every" to 30 seconds if that matters.

## Names of destinations

Public addresses in the top talkers are looked up in reverse DNS, using this machine's DNS servers. The company
running the network comes from Team Cymru's whois service (whois.cymru.com), and is shown when there is no DNS
name. Both services therefore see the addresses. Answers are remembered for a day.

Networks of well-known VPN services, such as Cato Networks and Zscaler, get a VPN badge. To add others, list
company names, addresses or ranges in `config.yaml`:

```yaml
vpn: [Example Networks, 198.51.100.7, 203.0.113.0/24]
```

## The network map

Nothing here keeps a list of which device is on which switch port that the app can read: the Netgear
Plus switches have no MAC address table in their web pages, and no SNMP. So the map is worked out from
what the checks already see, most certain first:

1. **Links you set** under `links:` in `config.yaml` (each end is `Device` or `Device:port`).
2. **Wi-Fi**: each AirPort's list of its clients, matched to your devices by address or name. A car that
   is away is shown by the access point it last joined.
3. **Traffic**: the two ends of a cable see the same traffic, in and out swapped. A day of port counters
   on the switches, AirPorts, firewall and NAS is compared; the ends must agree to within 20% and rise
   and fall together. Ports carrying nothing but the broadcasts every port sees are never joined, as
   those look alike everywhere.
4. **Port descriptions** on a switch that name a device, such as `Firewall`.
5. **The firewall's traffic log**, for which of its networks a device is on. Such a device is drawn on
   that network with *port not known*.

Anything still unplaced floats at the bottom; give it a line under `links:`. Switch ports with
something unknown on them are shown by their description. Traffic is shown as ↓ (away from the
internet) and ↑ (towards it), measured at the end nearer the internet where it can be, and never more
than the link's speed; *full speed* means the link was saturated. A link is drawn wider the more it
carries and turns amber above 70% of its speed. The tree is worked out again every ten minutes.

```yaml
links:
  - {from: "OCW switch:Port 1", to: Imou Knight}
  - {from: OCHswitch, to: Maxify}
```

## The Server page

`/server` watches the computer the app runs on, every 30 seconds: how busy the CPU is (with the load
average), memory and swap in use, the temperature, traffic on each network card, and how full each disk
is, network shares included. The page is mostly its history, over the last 24 hours or 7 days, with
each reading as it is now beside its name in the graph's key (point at one for the sizes behind it).
A share that stops answering (the NAS asleep, say) is marked *not
answering* rather than holding the page up, and isn't asked again until it answers. On a Raspberry Pi
the page shows the raspberry, and the model, system and uptime. The graphs keep 30 days, like the rest.
CPU, memory, swap and each disk share one graph, in percent; all the network cards share another, with
a different colour for what each receives and what it sends, and what it sends dashed; the temperature
has a third, against its limit, with the highest, lowest and average underneath. The graphs are tiles,
as on the Nerd Zone: drag one by its handle, make it narrower or wider, minimise or hide it, and the
layout is remembered by each browser (*Reset layout* puts it back).

Below them is the **system log** (`journalctl`), as on the Nerd Zone's log tiles: search it, pick the
levels to show, and it follows new lines as they come. Without systemd (on a Mac, say) it shows this
app's own messages instead. The service unit in `deploy/` puts the app in the `systemd-journal` group so
it can read the log: after updating, install the unit again (`sudo install -m 644
deploy/homenms.service /etc/systemd/system/`, `sudo systemctl daemon-reload`, `sudo systemctl restart
homenms`).

**Alerts.** Set limits under *This server* on the Admin page: CPU, memory and disk in percent,
temperature in °C, and network traffic in Mbit/s (either way). Leave one blank for no alert. Over a
limit, the reading turns red on the Server page and the computer's card in the Nerd Zone, and (unless
you untick it) the Home page's alarm says so. CPU and traffic are averages over 30 seconds, so a
moment's burst won't set them off. A Pi slows itself down at 80 °C, so 75 makes a useful warning.

The same in `config.yaml` (every key is optional):

```yaml
system:
  name: Raspberry Pi      # its own name by default
  limits: {cpu: 90, memory: 90, disk: 90, temperature: 75, traffic: null}   # null: no alert
  alarm: true             # false: leave it off the Home page's alarm
  journal: true           # false: no log; or one unit's messages, such as homenms
```

`system: false` turns the page off. The computer doesn't appear on the network map, as it's
already somewhere on it as itself.

## Running as a service on Linux

`deploy/` has a systemd unit, so the app starts at boot and restarts if it stops. The code goes in
`/opt/homenms`, owned by root; your settings and the database go in `/var/lib/homenms`, which only
the `homenms` user can read. Any distribution with systemd and Python 3.9 or later will do.

```sh
sudo apt install python3-venv iputils-ping openssh-client sqlite3     # or your distribution's equivalents

# A user for the service; its home holds config.yaml, .env, auth.json and the database
sudo useradd --system --create-home --home-dir /var/lib/homenms --shell /usr/sbin/nologin homenms
sudo chmod 700 /var/lib/homenms

# The code (run these in a copy of this folder)
sudo mkdir -p /opt/homenms
sudo cp -r homenms requirements.txt README.md COPYING deploy /opt/homenms/
sudo python3 -m venv /opt/homenms/.venv
sudo /opt/homenms/.venv/bin/pip install -r /opt/homenms/requirements.txt

# Your settings: copy them from the old machine, or start from config.example.yaml and .env.example
sudo install -o homenms -g homenms -m 600 config.yaml .env /var/lib/homenms/

# A `homenms` command that runs as the service's user, then a first check
sudo install -m 755 deploy/homenms /usr/local/bin/homenms
homenms set-password
homenms check

# Start it now and at every boot
sudo install -m 644 deploy/homenms.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now homenms
```

Day to day: `systemctl status homenms`, `journalctl -u homenms -f` for its own messages, and
`sudo systemctl restart homenms` after editing `/var/lib/homenms/config.yaml` by hand (with
`sudoedit`, which keeps the file's owner). To update, copy the new `homenms` folder into
`/opt/homenms`, run the `pip install` line again, and restart.

**Moving from another machine.** Copy `config.yaml`, `.env`, `auth.json` and `site-logo` (if you
set a logo) into `/var/lib/homenms` as above, owned by `homenms` with mode 600. Bring the history
with `sqlite3 homenms.db ".backup homenms-copy.db"` on the old machine, then install the copy as
`/var/lib/homenms/homenms.db` with the service stopped. Then point the devices at the new address:
the syslog targets on the firewall and the NAS, and the firewall's list of hosts allowed to use
SNMP. If the new machine runs a firewall, let in syslog (5514/udp), the dashboard (8080/tcp, or
80 and 443 with Caddy), and the Netgear switches' replies (63321/udp).

**If pings fail** with "Operation not permitted": the service can't gain privileges, so `ping`
relies on the kernel allowing unprivileged pings, which most distributions do. `sysctl
net.ipv4.ping_group_range` should print `0 2147483647`; if not, put
`net.ipv4.ping_group_range = 0 2147483647` in `/etc/sysctl.d/60-ping.conf` and run `sudo sysctl --system`.

**Logs over ssh** use the `homenms` user's keys and known hosts, in `/var/lib/homenms/.ssh`. Connect
once by hand as that user (`sudo -u homenms ssh user@server`) to accept the server's key.

### HTTPS with Caddy (optional)

The app speaks plain HTTP. That's fine if you only use it on the machine it runs on. If you open
it from other devices, Caddy in front gives it HTTPS, so the admin password and session cookie
aren't readable on your network. Keep `server.host: 127.0.0.1`, so the app can only be reached
through Caddy, and start from `deploy/Caddyfile`. It shows two ways to get a certificate: Caddy's
own (each device must trust it once), or a real one for a name in a domain you own.

The app already trusts the forwarded headers Caddy sends from the same machine, so failed logins
are counted per real address and the session cookie is marked HTTPS-only. Set
`server.require_login: true` too if the dashboard and logs should also need the login.

## Security

The Admin page always needs the login. The dashboard and logs don't, unless you set
`server.require_login: true`; do that before changing `server.host` to share it on your LAN.
The same goes for the Home page's photos and calendar: without it, anyone who can open the page can see them. The
app speaks plain HTTP, so on a LAN the password crosses the network unencrypted unless Caddy (above)
is in front.
`.env`, `auth.json` and `config.yaml` are git-ignored.
SNMP v2c and syslog are unencrypted, so keep them on your LAN.

## Adding a polling method

Subclass `Collector` in `homenms/collectors/`, return a `CheckResult` from `poll()`, and add it to
`COLLECTORS` in `homenms/collectors/__init__.py`. It can then be used under `checks:` in the config,
and its metrics are stored and graphed automatically.

## Tests

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```
