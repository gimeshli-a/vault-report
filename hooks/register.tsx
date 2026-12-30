import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Limit } from '../types'

const limits = atom({ plugin: 'vault-report', key: 'limits' } as const, [])

const NAMES: Record<string, string> = { five_hour: 'Day 5h', seven_day: 'Week', spend_limit: 'Spend' }

// A folder counts as a vault when its root has one of the usual entry files.
async function isVault($: EngineInterface, root: string): Promise<boolean> {
  for (const name of ['PROJECT_MAP.md', 'CLAUDE.md', 'AGENTS.md']) {
    if (await $.fs.exists(`${root}/${name}`)) {
      return true
    }
  }

  return false
}

// Rebuilds the HTML report with a local script; no model call is made.
// The report holds the person's prompts, so on its own it is written only where PROJECT_MAP.md is:
// CLAUDE.md alone is common in code projects, and there it takes a press of the button.
async function build($: EngineInterface, isAsked = false): Promise<string | null> {
  const { transcriptPath } = await $.session.info()
  const root = await $.session.root()

  const isAllowed = isAsked ? await isVault($, root) : await $.fs.exists(`${root}/PROJECT_MAP.md`)

  if (!transcriptPath || !isAllowed) {
    return null
  }

  const argv = ['python3', '-I', `${$.plugin.root}/scripts/report.py`, transcriptPath, root]
  const run = await $.process.run(argv, { timeoutMs: 60_000 })

  if (run.exitCode !== 0) {
    $.ui.toast('Отчёт по волту не собрался: ' + run.stderr.trim().split('\n').pop())

    return null
  }

  return JSON.parse(run.stdout).path
}

// Opens the report in the app's own browser pane, else in the system browser.
async function show($: EngineInterface, path: string) {
  try {
    const answer = await $.mcp.call('Claude_Browser', 'preview_start', { url: 'file://' + encodeURI(path) })

    if (!answer.isError) {
      return
    }
  } catch (error) {
    $.ui.toast('Встроенный браузер не открылся: ' + String(error).slice(0, 120))
  }

  await $.process.run(['open', path])
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const result = await next(e)
    const { rateLimits } = await $.session.usage()
    await update($, limits, () => rateLimits)
    await build($)

    return result
  })

  on('session.measure', async ($, e, next) => {
    await update($, limits, () => e.rateLimits)

    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    await build($)

    return result
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey) {
      return next(e)
    }

    const rows: Limit[] = await read($, limits)
    const { Box, Button, Text } = $.ui.resolve(e)

    // One row: the button, then each limit as name, short bar, percent and reset time.
    return (
      <Box justifyContent="space-between" alignItems="center">
        <Button
          key="report"
          label="Vault report"
          onPress={async () => {
            const path = await build($, true)

            if (path) {
              await show($, path)
            } else {
              $.ui.toast('Отчёт доступен в папке с PROJECT_MAP.md, CLAUDE.md или AGENTS.md')
            }
          }}
        />
        <Box gap="md" alignItems="center">
        {rows.map(row => (
          <Box key={row.kind} gap="sm" alignItems="center">
            <Text dimColor>{NAMES[row.kind] ?? row.kind}</Text>
            <Box backgroundColor="promptBorder" width={10} height={0.3}>
              <Box
                backgroundColor="suggestion"
                width={`${Math.min(100, Math.round(row.percentUsed))}%`}
                height={0.3}
              />
            </Box>
            <Text dimColor>
              {Math.round(row.percentUsed)}%
              {row.resetsAt
                ? ` · ${new Date(row.resetsAt).toLocaleString('en-US', row.kind === 'five_hour' ? { hour: '2-digit', minute: '2-digit' } : { weekday: 'short', hour: '2-digit', minute: '2-digit' })}`
                : ''}
            </Text>
          </Box>
        ))}
        </Box>
      </Box>
    )
  })
}
