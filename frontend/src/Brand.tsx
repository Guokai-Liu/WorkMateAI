export function Brand({ large = false }: { large?: boolean }) {
  return (
    <svg
      className={large ? "brand hero-brand" : "brand"}
      viewBox="0 0 64 56"
      fill="none"
      aria-hidden="true"
    >
      <path
        d="M2 9Q1 6 5 6H15Q18 6 19 9L30 42L26 51H19Q16 51 15 48Z"
        fill="#494AD2"
      />
      <path
        d="M16 49L28 11Q29 8 32 8H41L27 50Q26 52 23 52H19Q17 52 16 49Z"
        fill="#8487FF"
      />
      <path
        d="M30 9Q31 8 34 8H41L54 45L48 52H42Q39 52 38 49L28 17Z"
        fill="#4D4EDB"
      />
      <path
        d="M39 51L52 7Q53 4 56 4H62L50 47Q49 52 45 52H42Q40 52 39 51Z"
        fill="#888BFF"
      />
    </svg>
  );
}

// Decorative desk illustration. All task actions remain native buttons.
export function Desk() {
  return (
    <svg className="desk" aria-hidden="true" viewBox="0 0 244 146" fill="none">
      <defs>
        <linearGradient id="paper" x2="0.2" y2="1">
          <stop stopColor="#878af9" />
          <stop offset="1" stopColor="#4c4ecd" />
        </linearGradient>
      </defs>
      <path d="M9 114L121 75l107 33-110 34z" fill="#dfe1fc" />
      <path d="M24 105l83-27 84 23-89 29z" fill="#b5bbf9" />
      <g transform="translate(45 30) skewY(10)">
        <rect x="0" y="7" width="128" height="71" rx="7" fill="#4648b7" />
        <path d="M0 11V0a6 6 0 0 1 6-6h35l12 14z" fill="#4648b7" />
        <g transform="translate(30 -26) rotate(6)">
          <rect width="87" height="92" rx="6" fill="#fff" stroke="#c8cdfb" />
          <rect x="12" y="13" width="22" height="18" rx="4" fill="#e0e4ff" />
          <path
            d="M17 19l3 7 3-7 3 7 3-7"
            stroke="#6466df"
            strokeWidth="2.6"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
          <path
            d="M42 19h31m-31 8h22M13 42h61M13 51h45"
            stroke="#c2c8ff"
            strokeWidth="4"
            strokeLinecap="round"
          />
        </g>
        <path
          d="M2 73L17 25q2-6 9-6h111q8 0 6 8l-15 47q-1 5-8 5H8q-8 0-6-6"
          fill="url(#paper)"
        />
        <path
          d="M26 35h31"
          stroke="#ced1ff"
          strokeWidth="5"
          strokeLinecap="round"
        />
      </g>
      <g transform="translate(186 79) rotate(-8)">
        <circle r="23" fill="#4650bc" opacity=".18" cy="5" />
        <circle r="22" fill="#37ad93" stroke="white" strokeWidth="4" />
        <path
          d="M-9 0l6 6L10-6"
          stroke="white"
          strokeWidth="4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </g>
      <path
        d="M192 19v15m-7-7h14M29 65v10m-5-5h10"
        stroke="#878af9"
        strokeWidth="3"
        strokeLinecap="round"
      />
    </svg>
  );
}
