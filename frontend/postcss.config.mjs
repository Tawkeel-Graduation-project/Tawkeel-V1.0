// Tailwind CSS v4 through PostCSS, the setup in Next's own CSS guide.
// (The custom @tailwindcss/turbopack loader used before never picked up edits
// to globals.css while `next dev` was running.)
const config = {
  plugins: {
    "@tailwindcss/postcss": {},
  },
};

export default config;
