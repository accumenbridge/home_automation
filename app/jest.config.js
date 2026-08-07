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
  testMatch: ['**/__tests__/**/*.test.ts'],
  moduleFileExtensions: ['ts', 'tsx', 'js', 'json'],
  moduleNameMapper: {
    '^@connection/(.*)$': '<rootDir>/src/connection/$1',
    '^@api/(.*)$': '<rootDir>/src/api/$1',
    '^@i18n/(.*)$': '<rootDir>/src/i18n/$1',
  },
  collectCoverageFrom: [
    'src/connection/**/*.ts',
    'src/api/**/*.ts',
    'src/i18n/**/*.ts',
  ],
  transform: {
    '^.+\\.tsx?$': ['ts-jest', { tsconfig: '<rootDir>/tsconfig.json' }],
  },
  clearMocks: true,
  testTimeout: 10000,
};
