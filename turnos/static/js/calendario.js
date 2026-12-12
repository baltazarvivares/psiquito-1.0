// ---------------------------------------------------------------------------
// Calendario del psicólogo: navegación sin recargar la página.
//
// Los links marcados con [data-cal-nav] (‹ / Hoy / ›, Semana/Mes, mostrar u
// ocultar cancelados, número de día y "+N más") solo cambian los parámetros
// de la misma vista. Se pide esa URL con fetch, se reemplazan las regiones
// [data-cal-region] (el calendario y las acciones del header, cuyos links
// llevan next= y la fecha actual) y se actualiza la URL con pushState, sin
// mover el scroll (cada entrada del historial recuerda el suyo, ver abajo).
// Sin JS, o si algo falla, son links normales.
// ---------------------------------------------------------------------------
// Celular (≤720px): la semana se lee en lista y la grilla de horarios queda
// plegada ("Ver la grilla de horarios"); las referencias de colores también
// ("Ver referencias de colores e íconos"), para llegar antes al calendario.
// En pantallas anchas las dos están siempre abiertas (su botón no se ve).
// Sin JS se ven abiertas.
const ajustarGrillaCalendario = (() => {
  const celular = window.matchMedia ? window.matchMedia("(max-width: 720px)") : null;
  // Recordar la elección al navegar entre semanas sin recargar.
  const prefiereAbierto = { grilla: false, referencias: false };
  const plegar = (selector, clave) => {
    const details = document.querySelector(selector);
    if (!details) return;
    const resumen = details.querySelector("summary");
    if (resumen && !details.dataset.calPlegableListo) {
      details.dataset.calPlegableListo = "1";
      resumen.addEventListener("click", () => {
        prefiereAbierto[clave] = !details.open;
      });
    }
    details.open = !(celular && celular.matches) || prefiereAbierto[clave];
  };
  const aplicar = () => {
    plegar("[data-cal-grilla]", "grilla");
    plegar("[data-cal-referencias]", "referencias");
  };
  if (celular) {
    if (celular.addEventListener) {
      celular.addEventListener("change", aplicar);
    } else if (celular.addListener) {
      celular.addListener(aplicar);
    }
  }
  aplicar();
  return aplicar;
})();

(() => {
  const regionCalendario = document.querySelector('[data-cal-region="calendario"]');
  if (!regionCalendario || !window.fetch || !window.history || !window.history.pushState || !window.DOMParser) {
    return;
  }

  const rutaCalendario = window.location.pathname;
  let pedidoActual = 0;
  let controlador = null;

  // Anuncio para lectores de pantalla (fuera de las regiones reemplazadas).
  const anuncio = document.createElement("p");
  anuncio.className = "visually-hidden";
  anuncio.setAttribute("aria-live", "polite");
  regionCalendario.before(anuncio);

  // Scroll: lo maneja la página. Con la restauración automática el navegador
  // reposiciona en popstate antes de que llegue el contenido nuevo (salto) y
  // como todas las entradas comparten documento no sabe cuál era cuál. Por
  // eso es "manual" y cada entrada guarda su scroll en history.state: se
  // actualiza al scrollear (con debounce), antes de cada pushState y en
  // pagehide (seguir un link normal, F5, cerrar). Se restaura en popstate y
  // al cargar la página (volver desde editar un turno, F5). Si el navegador
  // no deja replaceState en pagehide, queda el último valor del debounce.
  if ("scrollRestoration" in window.history) {
    window.history.scrollRestoration = "manual";
  }

  const leerScroll = (estado) => {
    const scroll = estado && estado.scroll;
    return scroll && Number.isFinite(scroll.x) && Number.isFinite(scroll.y) ? scroll : null;
  };

  const guardarScroll = () => {
    try {
      window.history.replaceState(
        { ...(window.history.state || {}), calendario: true, scroll: { x: window.scrollX, y: window.scrollY } },
        "",
        window.location.href,
      );
    } catch (error) {
      // Límite de llamadas de algún navegador: no es grave, se pierde el scroll.
    }
  };

  const scrollInicial = leerScroll(window.history.state);
  window.history.replaceState(
    { ...(window.history.state || {}), calendario: true },
    "",
    window.location.href,
  );
  if (scrollInicial) {
    window.scrollTo(scrollInicial.x, scrollInicial.y);
    // Por si algo (fuentes, imágenes) cambia el alto antes de "load".
    if (document.readyState !== "complete") {
      window.addEventListener("load", () => {
        // Solo si quedó corto (página más baja al principio).
        if (window.scrollY < scrollInicial.y || window.scrollX < scrollInicial.x) {
          window.scrollTo(scrollInicial.x, scrollInicial.y);
        }
      }, { once: true });
    }
  }

  let esperaScroll = null;
  window.addEventListener("scroll", () => {
    window.clearTimeout(esperaScroll);
    esperaScroll = window.setTimeout(guardarScroll, 200);
  }, { passive: true });
  window.addEventListener("pagehide", () => {
    window.clearTimeout(esperaScroll);
    guardarScroll();
  });

  const navegacionNormal = (url) => {
    window.location.href = url;
  };

  const regiones = (raiz) => {
    const mapa = new Map();
    raiz.querySelectorAll("[data-cal-region]").forEach((elemento) => {
      mapa.set(elemento.dataset.calRegion, elemento);
    });
    return mapa;
  };

  const marcarCargando = (cargando) => {
    const region = document.querySelector('[data-cal-region="calendario"]');
    if (!region) return;
    region.classList.toggle("cal--cargando", cargando);
    region.setAttribute("aria-busy", cargando ? "true" : "false");
  };

  // origen: valor de data-cal-nav del link clickeado (o null en popstate).
  // scroll: posición a restaurar (popstate); si no, se conserva la actual.
  const cargar = (url, { push, origen, scroll = null }) => {
    pedidoActual += 1;
    const numero = pedidoActual;
    if (controlador) controlador.abort();
    controlador = window.AbortController ? new AbortController() : null;
    marcarCargando(true);

    fetch(url, {
      credentials: "same-origin",
      headers: { Accept: "text/html" },
      signal: controlador ? controlador.signal : undefined,
    })
      .then((respuesta) => {
        const final = new URL(respuesta.url || url, window.location.href);
        const tipo = respuesta.headers.get("Content-Type") || "";
        // Un redirect (p. ej. al login) o un error: navegación normal.
        if (!respuesta.ok || respuesta.redirected || final.pathname !== rutaCalendario || !tipo.includes("text/html")) {
          throw new Error("respuesta inesperada");
        }
        return respuesta.text();
      })
      .then((html) => {
        if (numero !== pedidoActual) return; // Llegó una respuesta más nueva.
        const nuevas = regiones(new DOMParser().parseFromString(html, "text/html"));
        const actuales = regiones(document);
        if (!nuevas.has("calendario") || nuevas.size !== actuales.size
            || [...actuales.keys()].some((nombre) => !nuevas.has(nombre))) {
          throw new Error("respuesta sin las regiones del calendario");
        }

        const foco = document.activeElement;
        const focoEnRegion = [...actuales.values()].some((region) => region.contains(foco));
        const destinoScroll = scroll || { x: window.scrollX, y: window.scrollY };

        if (push) {
          // La entrada que se deja guarda su scroll, para volver con "atrás".
          window.clearTimeout(esperaScroll);
          guardarScroll();
        }
        actuales.forEach((region, nombre) => {
          region.replaceWith(document.importNode(nuevas.get(nombre), true));
        });
        ajustarGrillaCalendario();
        if (push) {
          window.history.pushState({ calendario: true, scroll: destinoScroll }, "", url);
        }
        window.scrollTo(destinoScroll.x, destinoScroll.y);

        const titulo = document.getElementById("cal-titulo");
        anuncio.textContent = titulo ? titulo.textContent.trim() : "";

        // Foco: al link equivalente (‹, Hoy, ›, Semana…) o al título.
        if (focoEnRegion || origen) {
          const equivalente = origen && origen !== "dia"
            ? document.querySelector(`[data-cal-region="calendario"] [data-cal-nav="${origen}"]`)
            : null;
          const destino = equivalente || titulo;
          if (destino) destino.focus({ preventScroll: true });
        }
      })
      .catch((fallo) => {
        if (fallo && fallo.name === "AbortError") return;
        if (numero !== pedidoActual) return;
        navegacionNormal(url);
      })
      .finally(() => {
        if (numero === pedidoActual) {
          marcarCargando(false);
          controlador = null;
        }
      });
  };

  document.addEventListener("click", (evento) => {
    const link = evento.target.closest("a[data-cal-nav]");
    if (!link || evento.defaultPrevented || evento.button !== 0
        || evento.metaKey || evento.ctrlKey || evento.shiftKey || evento.altKey
        || (link.target && link.target !== "_self")) {
      return;
    }
    const destino = new URL(link.href, window.location.href);
    if (destino.origin !== window.location.origin || destino.pathname !== rutaCalendario) {
      return;
    }
    evento.preventDefault();
    // Link a la URL actual ("Hoy" estando en hoy, "Semana" estando en
    // semana): se recargan las regiones sin agregar una entrada idéntica al
    // historial, como hace el navegador con un link a la misma URL.
    const actual = new URL(window.location.href);
    destino.hash = "";
    actual.hash = "";
    cargar(destino.href, { push: destino.href !== actual.href, origen: link.dataset.calNav });
  });

  window.addEventListener("popstate", (evento) => {
    if (window.location.pathname !== rutaCalendario) {
      return;
    }
    // Un guardado pendiente pisaría el scroll de la entrada a la que se vuelve.
    window.clearTimeout(esperaScroll);
    cargar(window.location.href, { push: false, origen: null, scroll: leerScroll(evento.state) });
  });
})();
