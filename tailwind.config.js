module.exports = {
  darkMode: 'class',
  content: ['./agy_proxy/templates/dashboard.html'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', 'ui-sans-serif', 'system-ui', '-apple-system', 'BlinkMacSystemFont', 'sans-serif'],
        mono: ['"JetBrains Mono"', 'ui-monospace', 'monospace'],
      },
      colors: {
        brand: {
          50: '#eef2ff',
          400: '#818cf8',
          500: '#6366f1',
          600: '#4f46e5',
          700: '#4338ca',
        },
        dark: {
          bg: '#06080e',
          surface: '#0d1324',
          card: '#0d1324',
          cardHover: '#131c33',
          border: 'rgba(255, 255, 255, 0.08)',
        },
      },
    },
  },
};
