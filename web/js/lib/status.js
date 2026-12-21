// What this Wardroom instance can do right now, in a few words: the rail's status dot and the Settings header say
// the same thing from the same function.

/** Whether there is no credential at all for this person's agents: neither one of their own nor another they may use. */
export function noCredential(settings) {
  if (!settings || !settings.llm || settings.llm.mode !== 'live') return false;
  const own = settings.own_key;
  if (own && own.uses !== 'organization') return !own.uses;
  return !!settings.llm.api_key && !settings.llm.api_key.present;
}

/** @returns {{tone: 'ok'|'warn'|'err', notes: string[], text: string}} */
export function systemStatus(conn, settings, settingsError) {
  const notes = [];
  let tone = 'ok';
  if (conn === 'down') { tone = 'err'; notes.push('Live connection lost, retrying'); }
  else if (conn === 'connecting') { tone = 'warn'; notes.push('Connecting to live stream'); }
  if (settingsError && !settings) { tone = 'err'; notes.push('Server unreachable'); }
  if (settings) {
    if (noCredential(settings)) {
      if (tone === 'ok') tone = 'warn';
      notes.push('No model credentials yet');
    } else if (settings.own_key && settings.own_key.problem) {
      if (tone === 'ok') tone = 'warn';
      notes.push(settings.own_key.problem === 'missing' ? 'You need an API key of your own' : 'Your API key is not in use');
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
