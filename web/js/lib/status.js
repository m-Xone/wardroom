// What this Wardroom instance can do right now, in a few words: the rail's status dot and the Settings header say
// the same thing from the same function.

/** @returns {{tone: 'ok'|'warn'|'err', notes: string[], text: string}} */
export function systemStatus(conn, settings, settingsError) {
  const notes = [];
  let tone = 'ok';
  if (conn === 'down') { tone = 'err'; notes.push('Live connection lost, retrying'); }
  else if (conn === 'connecting') { tone = 'warn'; notes.push('Connecting to live stream'); }
  if (settingsError && !settings) { tone = 'err'; notes.push('Server unreachable'); }
  if (settings) {
    if (settings.llm && settings.llm.mode === 'live' && settings.llm.api_key && !settings.llm.api_key.present) {
      if (tone === 'ok') tone = 'warn';
      notes.push('No model credentials yet');
    }
    const sandbox = settings.sandbox;
    if (sandbox && (sandbox.mode === 'off' || sandbox.available === false)) {
      if (tone === 'ok') tone = 'warn';
      notes.push('Code execution unavailable');
    } else if (sandbox && sandbox.reduced === true) {
      // A calm note, not a warning: agents still run code, at a weaker isolation tier than gVisor (see Settings).
      notes.push('Sandbox isolation reduced');
    }
  }
  if (!notes.length) notes.push('All systems normal');
  return { tone, notes, text: notes.join(' · ') };
}
