// 첫 화면부터 저장한 테마, 메뉴 방향, 글꼴로 그린다.
  const FONT_KEY = 'ad-copy.font.v1';
  const THEME_KEY = 'theme';
  const NAV_KEY = 'ad-copy.navigation.v1';
  try {
    const savedTheme = localStorage.getItem(THEME_KEY);
    if (['dark', 'light', 'aurora', 'jade', 'citrus', 'seoul'].includes(savedTheme)) {
      document.documentElement.dataset.theme = savedTheme;
    }
    const savedNav = localStorage.getItem(NAV_KEY);
    // 이전 버전에서 오로라를 저장한 PC는 기존 왼쪽 메뉴로 시작한다.
    const legacySidebar = savedNav === null && savedTheme === 'aurora' && matchMedia('(min-width: 961px)').matches;
    if (savedNav === 'vertical' || legacySidebar) document.documentElement.dataset.nav = 'vertical';
    document.documentElement.dataset.font = localStorage.getItem(FONT_KEY) || 'barunpen';
  } catch (err) { /* 저장소가 막혀 있으면 기본 테마와 나눔바른펜을 쓴다. */ }
