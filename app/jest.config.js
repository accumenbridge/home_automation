/**
 * The connection layer, the API client and i18n are plain TypeScript with no
 * `react-native` import anywhere in them. That is deliberate and it is what
 * makes this config three lines of transform and nothing else: the whole of the
 * logic that decides whether a light switches can be exercised on a CI box with
 * no device, no emulator, no Metro bundler and no network.
 *
 * Time is injected (`src/connection/clock.ts`), sockets are injected
 * (`WebSocketFactory`) and HTTP is injected (`FetchLike`), so nothing here
 * needs fake timers or a mocked global.
 */
module.exports = {
  preset: 'ts-jest',
  testEnvironment: 'node',
  roots: ['<rootDir>/__tests__', '<rootDir>/src'],
  // `.tsx` as well as `.ts`. The three largest suites in this repo — the
  // consumer shell, the business shell and installer mode — are `.test.tsx`
  // because they import types out of `.tsx` screens. A `*.test.ts` pattern
  // matched none of them and jest reported green over ~3,800 lines of tests
  // that had never once executed.
  testMatch: ['**/__tests__/**/*.test.ts?(x)'],
  moduleFileExtensions: ['ts', 'tsx', 'js', 'json'],
  moduleNameMapper: {
    '^@connection/(.*)$': '<rootDir>/src/connection/$1',
    '^@api/(.*)$': '<rootDir>/src/api/$1',
    '^@i18n/(.*)$': '<rootDir>/src/i18n/$1',
  },
  // Every `.ts` file, and no `.tsx`. That split is the app's testing strategy
  // rather than an omission: all of the logic that decides anything lives in
  // `.ts` with no `react-native` import, and the `.tsx` files are rendering
  // only. They are checked by `tsc` against the model types and by the
  // hardcoded-string scan in `__tests__/screens.test.tsx`; running them would
  // need a renderer, and a renderer would need an emulator.
  //
  // This used to list three folders. The consumer shell, the Business shell
  // and installer mode were all outside it, so ~19,000 lines of source
  // reported no coverage figure at all -- which reads as "not measured" and
  // was in fact "not looked at".
  collectCoverageFrom: ['src/**/*.ts', '!src/**/*.d.ts'],
  transform: {
    '^.+\\.tsx?$': ['ts-jest', { tsconfig: '<rootDir>/tsconfig.json' }],
  },
  clearMocks: true,
  testTimeout: 10000,
};
