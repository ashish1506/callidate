// =============================================================================
// Callidate — commitlint configuration (Phase 0.2 / BIBLE [SHARED-CQ] §11).
// Enforces Conventional Commits with an allow-list of project scopes.
//
// Allowed types  : feat | fix | chore | refactor | test | docs | ci | build | perf
// Allowed scopes : agent | web | infra | db | docs | repo | ci
// (Scope is OPTIONAL — `chore: ok` is valid, `chore(agent): ok` is valid,
//  `chore(unknown): ok` is rejected, `bad: nope` is rejected.)
// =============================================================================

/** @type {import('@commitlint/types').UserConfig} */
module.exports = {
  extends: ['@commitlint/config-conventional'],
  rules: {
    'type-enum': [
      2,
      'always',
      ['feat', 'fix', 'chore', 'refactor', 'test', 'docs', 'ci', 'build', 'perf'],
    ],
    'scope-enum': [
      2,
      'always',
      ['agent', 'web', 'infra', 'db', 'docs', 'repo', 'ci'],
    ],
    'scope-empty': [0],
    'subject-case': [0],
    'subject-max-length': [2, 'always', 100],
    'header-max-length': [2, 'always', 120],
  },
};
