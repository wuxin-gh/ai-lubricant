// Both HTML clients receive JSON copies of the same Bot in different rooms.
// Index each immutable snapshot once, keeping room order and Bot identity separate.
export function botKey(bot) {
  return `${bot?.host || 'local'}::${bot?.id || bot?.name || ''}`
}

const indexes = new WeakMap()

export function membershipIndex(snapshot) {
  if (!snapshot) return { groups: [], bots: [], soloBots: [], byKey: new Map() }
  if (indexes.has(snapshot)) return indexes.get(snapshot)

  const source = snapshot.groups || snapshot.teams || []
  const groups = source.map((group) => ({ ...group, bots: [] }))
  const byKey = new Map()
  function remember(bot) {
    const key = botKey(bot)
    if (!byKey.has(key)) {
      byKey.set(key, { bot, groups: new Set(), ids: new Set(), names: new Set(), ambiguous: false })
    }
    const entry = byKey.get(key)
    if (entry.bot.name !== bot.name || (entry.bot.folderWorkspaceId && bot.folderWorkspaceId &&
      entry.bot.folderWorkspaceId !== bot.folderWorkspaceId)) entry.ambiguous = true
    for (const id of bot.groupIds || []) entry.ids.add(id)
    for (const name of bot.groupNames || []) entry.names.add(name)
    return entry
  }

  function link(entry, group) {
    if (!group || entry.groups.has(group)) return
    entry.groups.add(group)
    group.bots.push(entry.bot)
  }

  source.forEach((group, i) => {
    for (const bot of group.bots || []) link(remember(bot), groups[i])
  })
  for (const bot of snapshot.bots || []) remember(bot)
  for (const bot of snapshot.soloBots || []) {
    const entry = remember(bot)
    if (entry.inSolo) entry.ambiguous = true
    entry.inSolo = true
  }

  // Older and compact snapshots may carry only group.botIds or bot.groupIds.
  // Bare IDs / titles are used only when they resolve to a single target.
  const entries = [...byKey.values()]
  source.forEach((group, i) => {
    if (group.bots?.length) return
    for (const id of group.botIds || []) {
      const matches = entries.filter((entry) => entry.bot.id === id)
      if (matches.length === 1) link(matches[0], groups[i])
    }
  })
  const bots = []
  const soloBots = []
  for (const entry of entries) {
    const { bot, ids, names } = entry
    // A legacy groupId only names one room. A list of titles may name more.
    if (!ids.size && !entry.groups.size && !names.size && bot.groupId) ids.add(bot.groupId)
    for (const id of ids) {
      const matches = groups.filter((group) => group.id === id || group.groupId === id)
      if (matches.length === 1) link(entry, matches[0])
    }
    if (!ids.size) {
      for (const name of names) {
        const matches = groups.filter((group) => group.name === name)
        if (matches.length === 1) link(entry, matches[0])
      }
    }
    for (const group of entry.groups) {
      ids.add(group.id)
      names.add(group.name)
    }
    const item = { ...bot, groupIds: [...ids], groupNames: [...names] }
    bots.push(item)
    if (!entry.groups.size && !bot.groupIds?.length && !names.size) soloBots.push(item)
  }
  const index = { groups, bots, soloBots, byKey }
  indexes.set(snapshot, index)
  return index
}
