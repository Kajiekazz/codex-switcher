import { join } from "node:path"
import { homedir } from "node:os"
import { create, OpenTunnelStorage } from "@opentunnel/client"

// Do not share OpenCode's default tunnel, certificate store or route names.
export function openClient() {
  const home = process.env.LOCALAPPDATA || join(homedir(), "AppData", "Local")
  const store = OpenTunnelStorage.xdg({
    env: { XDG_DATA_HOME: join(home, "SwitcherOpenTunnelDemo") },
  })
  return create({ api: "https://opentunnel.xyz", store })
}

export function publicAddress(connection, route) {
  const address = connection.urls[route]
  const host = connection.tunnel.hostname
  if (!/^[a-z0-9-]+\.opentunnel\.xyz$/.test(host) ||
      address !== `https://${route}.${host}`) {
    throw new Error("Unexpected tunnel address")
  }
  return address
}
