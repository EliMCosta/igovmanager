// Restaura o estado recolhido da sidebar antes do CSS aplicar (evita flash).
try {
  if (window.localStorage.getItem("govtic-sidebar") === "collapsed") {
    document.documentElement.dataset.sidebar = "collapsed";
  }
} catch (error) {}
