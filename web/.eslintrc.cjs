// =============================================================================
// Callidate — web ESLint configuration (Phase 0.2 / BIBLE §C.4).
// Wired before Next.js scaffolding so the pre-commit hook has a real config
// to point at; actual ts/tsx files arrive in Phase 4.
// =============================================================================

/** @type {import('eslint').Linter.Config} */
module.exports = {
  root: true,
  parser: '@typescript-eslint/parser',
  parserOptions: {
    ecmaVersion: 'latest',
    sourceType: 'module',
  },
  plugins: ['@typescript-eslint'],
  extends: [
    'next/core-web-vitals',
    'plugin:@typescript-eslint/recommended',
  ],
  ignorePatterns: [
    '.next/',
    'node_modules/',
    'out/',
    'dist/',
    'coverage/',
    'next-env.d.ts',
  ],
  rules: {
    '@typescript-eslint/consistent-type-imports': 'error',
    '@typescript-eslint/no-unused-vars': [
      'error',
      { argsIgnorePattern: '^_', varsIgnorePattern: '^_' },
    ],
    'no-console': ['warn', { allow: ['warn', 'error'] }],
  },
};
