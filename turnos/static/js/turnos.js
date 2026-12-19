document.querySelectorAll("[data-confirm]").forEach((element) => {
  const form = element.closest("form");
  if (!form) {
    return;
  }
  form.addEventListener("submit", (event) => {
    const message = element.dataset.confirm;
    if (message && !window.confirm(message)) {
      event.preventDefault();
    }
  });
});

// "Copiar link": usa el portapapeles si está disponible (requiere HTTPS o
// localhost); si no, deja el texto seleccionado para copiarlo a mano.
document.querySelectorAll("[data-copiar]").forEach((button) => {
  const input = document.getElementById(button.dataset.copiar);
  if (!input) {
    return;
  }
  const textoOriginal = button.textContent;
  const avisar = (texto) => {
    button.textContent = texto;
    window.setTimeout(() => {
      button.textContent = textoOriginal;
    }, 2000);
  };
  button.addEventListener("click", () => {
    const seleccionar = () => {
      input.focus();
      input.select();
      avisar("Seleccionado: Ctrl+C");
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard
        .writeText(input.value)
        .then(() => avisar(button.dataset.copiadoLabel || "Copiado"))
        .catch(seleccionar);
    } else {
      seleccionar();
    }
  });
});

// ---------------------------------------------------------------------------
// Alta de turno: "Paciente existente" | "Paciente nuevo". Muestra solo el
// bloque elegido y deshabilita el otro (sus campos no se envían). Sin JS se
// ven los dos y el servidor usa el valor del radio.
// ---------------------------------------------------------------------------
document.querySelectorAll("[data-modo-paciente]").forEach((root) => {
  const radios = Array.from(root.querySelectorAll('input[type="radio"][name$="modo_paciente"]'));
  const bloques = Array.from(root.querySelectorAll("[data-modo-bloque]"));
  const aplicar = () => {
    const elegido = radios.find((radio) => radio.checked);
    bloques.forEach((bloque) => {
      const activo = !elegido || bloque.dataset.modoBloque === elegido.value;
      bloque.hidden = !activo;
      bloque.disabled = !activo;
    });
  };
  radios.forEach((radio) => radio.addEventListener("change", aplicar));
  aplicar();
});

// Buscador del select de pacientes de la cartera (solo si son muchos).
const normalizarTexto = (texto) =>
  texto.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase().trim();

document.querySelectorAll("[data-filtro-pacientes]").forEach((input) => {
  const select = document.getElementById(input.dataset.filtroPacientes);
  const campo = input.closest("[data-filtro-pacientes-campo]");
  if (!select || !campo) {
    return;
  }
  const opciones = Array.from(select.options);
  const vacia = opciones.find((opcion) => opcion.value === "");
  const pacientes = opciones.filter((opcion) => opcion.value !== "");
  if (pacientes.length < 8) {
    return;
  }
  campo.hidden = false;
  const estado = campo.querySelector("[data-filtro-pacientes-estado]");
  input.addEventListener("input", () => {
    const termino = normalizarTexto(input.value);
    const seleccionado = select.value;
    const visibles = pacientes.filter(
      (opcion) => !termino || normalizarTexto(opcion.text).includes(termino)
    );
    // Se reconstruye la lista: ocultar <option> no funciona en todos los
    // navegadores (iOS).
    select.replaceChildren(...(vacia ? [vacia] : []), ...visibles);
    select.value = visibles.some((opcion) => opcion.value === seleccionado) ? seleccionado : "";
    if (estado) {
      estado.textContent = termino
        ? `${visibles.length} de ${pacientes.length} pacientes`
        : "";
    }
  });
});

// ---------------------------------------------------------------------------
// Selector de día y horario: mini calendario mensual + horarios libres del
// día (GET data-url?mes=AAAA-MM[&excluir=id]). Completa los inputs fecha y
// hora del formulario, que siguen siendo los que se envían. "Otro horario"
// muestra el input de hora para cargar uno fuera de la rutina.
// ---------------------------------------------------------------------------
const MESES = [
  "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
  "agosto", "septiembre", "octubre", "noviembre", "diciembre",
];
const DIAS_SEMANA = ["domingo", "lunes", "martes", "miércoles", "jueves", "viernes", "sábado"];
const DIAS_CORTOS = ["Lu", "Ma", "Mi", "Ju", "Vi", "Sá", "Do"];
// Igual que services.MESES_SELECTOR_ADELANTE (solo si falta data-mes-max).
const MESES_SELECTOR_ADELANTE = 24;
const MENSAJE_FUERA_DE_RANGO = "El calendario no muestra horarios libres de este mes. Cargá el horario con \"Otro horario\".";

const dos = (numero) => String(numero).padStart(2, "0");
const isoFecha = (anio, mes, dia) => `${anio}-${dos(mes + 1)}-${dos(dia)}`;
const claveMes = (anio, mes) => `${anio}-${dos(mes + 1)}`;
const parsearIso = (valor) => {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(valor || "");
  return match ? { anio: +match[1], mes: +match[2] - 1, dia: +match[3] } : null;
};
const capitalizar = (texto) => texto.charAt(0).toUpperCase() + texto.slice(1);
const nombreDia = (iso) => {
  const f = parsearIso(iso);
  return DIAS_SEMANA[new Date(f.anio, f.mes, f.dia).getDay()];
};
const fechaCorta = (iso) => {
  const f = parsearIso(iso);
  return `${dos(f.dia)}/${dos(f.mes + 1)}`;
};
const crear = (tag, props = {}, hijos = []) => {
  const elemento = document.createElement(tag);
  Object.entries(props).forEach(([clave, valor]) => {
    if (clave === "class") {
      elemento.className = valor;
    } else if (clave === "text") {
      elemento.textContent = valor;
    } else if (valor !== null && valor !== undefined && valor !== false) {
      elemento.setAttribute(clave, valor === true ? "" : valor);
    }
  });
  hijos.forEach((hijo) => elemento.append(hijo));
  return elemento;
};

let contadorSelectores = 0;

document.querySelectorAll("[data-selector-turno]").forEach((root) => {
  const ui = root.querySelector("[data-selector-ui]");
  const campoFecha = root.querySelector("[data-campo-fecha]");
  const campoHora = root.querySelector("[data-campo-hora]");
  const inputFecha = campoFecha && campoFecha.querySelector("input");
  const inputHora = campoHora && campoHora.querySelector("input");
  const hoy = parsearIso(root.dataset.hoy);
  if (!ui || !inputFecha || !inputHora || !hoy || !window.fetch) {
    return; // Sin soporte: quedan los inputs date/time comunes.
  }
  contadorSelectores += 1;
  const prefijo = `selector-turno-${contadorSelectores}`;
  const hoyIso = isoFecha(hoy.anio, hoy.mes, hoy.dia);

  // Estado.
  const cache = new Map(); // "AAAA-MM" -> {dias} | Promise
  const inicial = parsearIso(inputFecha.value);
  const horaInicial = (inputHora.value || "").slice(0, 5);
  let visible = inicial ? { anio: inicial.anio, mes: inicial.mes } : { anio: hoy.anio, mes: hoy.mes };
  let fechaElegida = inicial ? inputFecha.value : "";
  let manualAbierto = false;
  let error = "";
  // Límites de navegación = meses que acepta el endpoint (data-mes-min/max,
  // que ya incluyen el mes del turno que se edita). Fuera de ese rango no se
  // consulta al servidor: se ofrece directamente "Otro horario".
  const indiceMes = (anio, mes) => anio * 12 + mes;
  const indiceDeClave = (valor) => {
    const match = /^(\d{4})-(\d{2})$/.exec(valor || "");
    return match ? indiceMes(+match[1], +match[2] - 1) : null;
  };
  const minimo = indiceDeClave(root.dataset.mesMin) ?? indiceMes(hoy.anio, hoy.mes);
  const maximo = indiceDeClave(root.dataset.mesMax) ?? indiceMes(hoy.anio, hoy.mes) + MESES_SELECTOR_ADELANTE;
  const enRango = (anio, mes) => minimo <= indiceMes(anio, mes) && indiceMes(anio, mes) <= maximo;

  // Los inputs reales quedan ocultos (fecha) o dentro de "Otro horario"
  // (hora). Se quita "required" para que el navegador no intente enfocar
  // un campo oculto: la validación la hace el submit de abajo y el servidor.
  inputFecha.required = false;
  inputHora.required = false;
  root.querySelector(".selector-turno__campos").hidden = true;

  // --- Estructura ---
  const titulo = crear("span", { class: "mini-cal__titulo", "aria-live": "polite", id: `${prefijo}-titulo` });
  const anterior = crear("button", { type: "button", class: "mini-cal__flecha", "aria-label": "Mes anterior", text: "‹" });
  const siguiente = crear("button", { type: "button", class: "mini-cal__flecha", "aria-label": "Mes siguiente", text: "›" });
  const grilla = crear("div", { class: "mini-cal__grilla", role: "group", "aria-labelledby": `${prefijo}-titulo` });
  const calendario = crear("div", { class: "mini-cal" }, [
    crear("div", { class: "mini-cal__nav" }, [anterior, titulo, siguiente]),
    grilla,
    crear("p", { class: "mini-cal__leyenda" }, [
      crear("span", { class: "mini-cal__punto", "aria-hidden": "true" }),
      " Días con horarios libres",
    ]),
  ]);
  const tituloHorarios = crear("p", { class: "selector-turno__subtitulo", id: `${prefijo}-horarios` });
  const chips = crear("div", { class: "agenda-slots selector-turno__chips", role: "group", "aria-labelledby": `${prefijo}-horarios` });
  const mensaje = crear("p", { class: "secondary-cell selector-turno__mensaje" });
  const panelManual = crear("div", { class: "selector-turno__manual", id: `${prefijo}-manual`, hidden: true });
  const botonManual = crear("button", {
    type: "button",
    class: "selector-turno__otro",
    "aria-expanded": "false",
    "aria-controls": `${prefijo}-manual`,
    text: "Otro horario",
  });
  panelManual.append(
    campoHora,
    crear("p", {
      class: "secondary-cell",
      text: "Para atender fuera de tu rutina. Se valida igual: no puede pisar otro turno ni un bloqueo.",
    })
  );
  const horarios = crear("div", { class: "selector-turno__horarios" }, [
    tituloHorarios, chips, mensaje, botonManual, panelManual,
  ]);
  const resumen = crear("p", { class: "selector-turno__resumen", "aria-live": "polite" });
  ui.append(crear("div", { class: "selector-turno__cuerpo" }, [calendario, horarios]), resumen);
  ui.hidden = false;

  // --- Datos ---
  const cargarMes = (anio, mes) => {
    const clave = claveMes(anio, mes);
    if (!enRango(anio, mes)) {
      const fallo = new Error("fuera de rango");
      fallo.fueraDeRango = true;
      return Promise.reject(fallo);
    }
    if (!cache.has(clave)) {
      const params = new URLSearchParams({ mes: clave });
      if (root.dataset.excluir) {
        params.set("excluir", root.dataset.excluir);
      }
      const promesa = fetch(`${root.dataset.url}?${params}`, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      })
        .then((respuesta) => {
          if (!respuesta.ok) {
            throw new Error(String(respuesta.status));
          }
          return respuesta.json();
        })
        .then((datos) => {
          cache.set(clave, datos.dias || {});
          return datos.dias || {};
        })
        .catch((fallo) => {
          cache.delete(clave);
          throw fallo;
        });
      cache.set(clave, promesa);
    }
    return Promise.resolve(cache.get(clave));
  };
  const libresDe = (iso) => {
    const f = parsearIso(iso);
    const datos = f && cache.get(claveMes(f.anio, f.mes));
    return datos && !(datos instanceof Promise) ? datos[iso] || [] : null;
  };

  // --- Render ---
  const actualizarResumen = () => {
    resumen.classList.remove("selector-turno__resumen--error");
    if (fechaElegida && inputHora.value) {
      resumen.textContent = `${capitalizar(nombreDia(fechaElegida))} ${fechaCorta(fechaElegida)} a las ${inputHora.value.slice(0, 5)}`;
    } else if (fechaElegida) {
      resumen.textContent = `${capitalizar(nombreDia(fechaElegida))} ${fechaCorta(fechaElegida)}: elegí un horario.`;
    } else {
      resumen.textContent = "Elegí un día en el calendario.";
    }
  };

  const renderHorarios = () => {
    chips.replaceChildren();
    mensaje.textContent = "";
    if (!fechaElegida) {
      tituloHorarios.textContent = "Elegí un día para ver los horarios libres.";
      botonManual.hidden = true;
      panelManual.hidden = true;
      actualizarResumen();
      return;
    }
    botonManual.hidden = false;
    tituloHorarios.textContent = `Horarios libres del ${nombreDia(fechaElegida)} ${fechaCorta(fechaElegida)}`;
    const libres = libresDe(fechaElegida);
    const horaActual = inputHora.value.slice(0, 5);
    if (libres === null) {
      mensaje.textContent = error || "Cargando horarios…";
    } else if (!libres.length) {
      mensaje.textContent = "No hay horarios libres este día. Podés cargar otro horario.";
    }
    (libres || []).forEach((hora) => {
      const elegido = !manualAbierto && hora === horaActual;
      const chip = crear("button", {
        type: "button",
        class: `btn btn-secondary agenda-slot selector-turno__chip${elegido ? " selector-turno__chip--activo" : ""}`,
        "aria-pressed": elegido ? "true" : "false",
        text: hora,
      });
      chip.addEventListener("click", () => {
        inputHora.value = hora;
        cerrarManual();
        renderHorarios();
        chips.querySelector('[aria-pressed="true"]')?.focus();
      });
      chips.append(chip);
    });
    botonManual.setAttribute("aria-expanded", manualAbierto ? "true" : "false");
    panelManual.hidden = !manualAbierto;
    actualizarResumen();
  };

  const renderCalendario = (enfocar = false) => {
    const { anio, mes } = visible;
    titulo.textContent = `${capitalizar(MESES[mes])} ${anio}`;
    anterior.disabled = indiceMes(anio, mes) <= minimo;
    siguiente.disabled = indiceMes(anio, mes) >= maximo;
    const datos = cache.get(claveMes(anio, mes));
    const cargado = datos && !(datos instanceof Promise) ? datos : null;
    grilla.setAttribute("aria-busy", cargado || error ? "false" : "true");

    grilla.replaceChildren(
      ...DIAS_CORTOS.map((dia) => crear("span", { class: "mini-cal__dow", "aria-hidden": "true", text: dia }))
    );
    const offset = (new Date(anio, mes, 1).getDay() + 6) % 7; // lunes primero
    for (let i = 0; i < offset; i += 1) {
      grilla.append(crear("span", { class: "mini-cal__vacio", "aria-hidden": "true" }));
    }
    const cantidad = new Date(anio, mes + 1, 0).getDate();
    let enfocable = null;
    const botones = [];
    for (let dia = 1; dia <= cantidad; dia += 1) {
      const iso = isoFecha(anio, mes, dia);
      const pasado = iso < hoyIso;
      const libres = cargado ? cargado[iso] || [] : null;
      const elegido = iso === fechaElegida;
      const clases = ["mini-cal__dia"];
      if (iso === hoyIso) clases.push("mini-cal__dia--hoy");
      if (libres && libres.length) clases.push("mini-cal__dia--libre");
      if (libres && !libres.length && !pasado) clases.push("mini-cal__dia--sin-libres");
      if (elegido) clases.push("mini-cal__dia--elegido");
      let etiqueta = `${capitalizar(nombreDia(iso))} ${dia} de ${MESES[mes]}`;
      if (pasado && !elegido) {
        etiqueta += ", pasado";
      } else if (libres) {
        etiqueta += libres.length
          ? `, ${libres.length} horario${libres.length === 1 ? "" : "s"} libre${libres.length === 1 ? "" : "s"}`
          : ", sin horarios libres";
      }
      if (iso === hoyIso) etiqueta += ", hoy";
      const boton = crear("button", {
        type: "button",
        class: clases.join(" "),
        "aria-pressed": elegido ? "true" : "false",
        "aria-label": etiqueta,
        "aria-current": iso === hoyIso ? "date" : null,
        "data-fecha": iso,
        tabindex: "-1",
        text: String(dia),
        // El día del turno que se edita sigue elegible aunque ya haya pasado.
        disabled: pasado && !elegido,
      });
      boton.addEventListener("click", () => elegirDia(iso));
      botones.push(boton);
      grilla.append(boton);
      if (elegido) enfocable = boton;
    }
    // Tabulación "roving": un solo día enfocable; flechas para moverse.
    enfocable =
      enfocable ||
      botones.find((b) => b.dataset.fecha === hoyIso) ||
      botones.find((b) => !b.disabled) ||
      botones[0];
    enfocable.tabIndex = 0;
    if (enfocar) enfocable.focus();
  };

  const mostrarMes = (anio, mes, enfocar = false) => {
    visible = { anio, mes };
    error = "";
    renderCalendario(enfocar);
    cargarMes(anio, mes)
      .then(() => {
        if (visible.anio === anio && visible.mes === mes) {
          const conFoco = grilla.contains(document.activeElement);
          renderCalendario(enfocar || conFoco);
          renderHorarios();
        }
      })
      .catch((fallo) => {
        if (fallo && fallo.fueraDeRango) {
          error = MENSAJE_FUERA_DE_RANGO;
          if (fechaElegida) {
            manualAbierto = true;
          }
        } else {
          error = "No se pudieron cargar los horarios libres. Podés usar \"Otro horario\".";
        }
        renderCalendario();
        renderHorarios();
      });
  };

  const elegirDia = (iso) => {
    if (iso !== fechaElegida && !manualAbierto) {
      inputHora.value = "";
    }
    fechaElegida = iso;
    inputFecha.value = iso;
    const f = parsearIso(iso);
    if (f.anio !== visible.anio || f.mes !== visible.mes) {
      mostrarMes(f.anio, f.mes, true);
    } else {
      renderCalendario(true);
    }
    renderHorarios();
  };

  const cerrarManual = () => {
    manualAbierto = false;
  };

  botonManual.addEventListener("click", () => {
    manualAbierto = !manualAbierto;
    if (!manualAbierto) {
      const libres = libresDe(fechaElegida) || [];
      if (!libres.includes(inputHora.value.slice(0, 5))) {
        inputHora.value = "";
      }
    }
    renderHorarios();
    if (manualAbierto) {
      inputHora.focus();
    }
  });
  inputHora.addEventListener("input", actualizarResumen);
  inputHora.addEventListener("change", actualizarResumen);

  anterior.addEventListener("click", () => {
    const d = new Date(visible.anio, visible.mes - 1, 1);
    mostrarMes(d.getFullYear(), d.getMonth());
  });
  siguiente.addEventListener("click", () => {
    const d = new Date(visible.anio, visible.mes + 1, 1);
    mostrarMes(d.getFullYear(), d.getMonth());
  });

  grilla.addEventListener("keydown", (evento) => {
    const actual = evento.target.closest("[data-fecha]");
    if (!actual) return;
    const pasos = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 };
    const botones = Array.from(grilla.querySelectorAll("[data-fecha]"));
    let indice = botones.indexOf(actual);
    if (evento.key in pasos) {
      indice += pasos[evento.key];
    } else if (evento.key === "Home") {
      indice = 0;
    } else if (evento.key === "End") {
      indice = botones.length - 1;
    } else {
      return;
    }
    evento.preventDefault();
    if (indice < 0 || indice >= botones.length) {
      // Fuera del mes: navegar al mes contiguo si está permitido.
      const boton = indice < 0 ? anterior : siguiente;
      if (!boton.disabled) boton.click();
      return;
    }
    const destino = botones[indice];
    botones.forEach((b) => { b.tabIndex = -1; });
    destino.tabIndex = 0;
    destino.focus();
  });

  // Submit: exigir día y horario con un mensaje claro (el servidor valida igual).
  const form = root.closest("form");
  if (form) {
    form.addEventListener("submit", (evento) => {
      if (fechaElegida && inputHora.value) return;
      evento.preventDefault();
      resumen.textContent = fechaElegida
        ? "Elegí un horario libre o cargá otro horario."
        : "Elegí un día en el calendario.";
      resumen.classList.add("selector-turno__resumen--error");
      (grilla.querySelector('[tabindex="0"]') || grilla).focus();
    });
  }

  // Inicial: preselección (precarga desde el calendario o turno en edición).
  // Si la hora inicial no está entre los libres, se muestra en "Otro horario".
  const iniciar = () => {
    renderHorarios();
    mostrarMes(visible.anio, visible.mes);
    if (fechaElegida && horaInicial) {
      cargarMes(visible.anio, visible.mes)
        .then(() => {
          if (!(libresDe(fechaElegida) || []).includes(horaInicial) && inputHora.value) {
            manualAbierto = true;
          }
          renderHorarios();
        })
        .catch((fallo) => {
          manualAbierto = Boolean(inputHora.value) || Boolean(fallo && fallo.fueraDeRango);
          renderHorarios();
        });
    }
  };
  // Dentro de un <details> cerrado (panel de la agenda) se carga al abrirlo.
  const details = root.closest("details");
  if (details && !details.open) {
    renderHorarios();
    renderCalendario();
    details.addEventListener("toggle", function alAbrir() {
      if (details.open) {
        details.removeEventListener("toggle", alAbrir);
        iniciar();
      }
    });
  } else {
    iniciar();
  }
});

// ---------------------------------------------------------------------------
// Alta de turno: "Repetir". Muestra "Termina" solo si el turno se repite y,
// dentro, solo el campo de la opción elegida (fecha / cantidad / sin fin).
// El botón pasa a "Ver fechas de la serie" (el servidor muestra la
// previsualización antes de crear). Sin JS se ven todos los campos.
// ---------------------------------------------------------------------------
document.querySelectorAll("[data-serie-campos]").forEach((root) => {
  const repetir = root.querySelector('select[name$="repetir"]');
  const fin = root.querySelector("[data-serie-fin]");
  const radios = Array.from(root.querySelectorAll('input[type="radio"][name$="termina"]'));
  const opciones = Array.from(root.querySelectorAll("[data-serie-termina]"));
  const form = root.closest("form");
  const boton = form && form.querySelector("[data-serie-submit]");
  // "Cobro" no aplica a las series: se oculta (el servidor igual lo ignora).
  const cobro = form && form.querySelector("[data-cobro-campos]");
  const textoOriginal = boton ? boton.textContent : "";
  if (!repetir || !fin) {
    return;
  }
  const aplicar = () => {
    const repite = repetir.value !== "no";
    fin.hidden = !repite;
    if (cobro) {
      cobro.hidden = repite;
    }
    const elegido = radios.find((radio) => radio.checked);
    opciones.forEach((opcion) => {
      const activo = repite && elegido && opcion.dataset.serieTermina === elegido.value;
      opcion.hidden = !activo;
      opcion.querySelectorAll("input").forEach((input) => {
        input.disabled = !activo;
      });
    });
    if (boton) {
      boton.textContent = repite ? boton.dataset.textoSerie : textoOriginal;
    }
  };
  repetir.addEventListener("change", aplicar);
  radios.forEach((radio) => radio.addEventListener("change", aplicar));
  aplicar();
});

// ---------------------------------------------------------------------------
// "Cobro" del alta/edición de un turno ("Cobrar para confirmar"):
// - recalcula el monto de la etiqueta al cambiar el precio (misma regla que
//   ConfiguracionCobro.monto_a_cobrar; sin JS la etiqueta dice "según el
//   precio del turno");
// - si el estado deja de ser "Sin confirmar", pasa a "Sin cobrar" y muestra
//   la aclaración. El servidor valida todo igual.
// ---------------------------------------------------------------------------
document.querySelectorAll("[data-cobro-campos]").forEach((cobro) => {
  const form = cobro.closest("form");
  if (!form) {
    return;
  }
  const radioSi = cobro.querySelector('input[type="radio"][value="si"]');
  const radioNo = cobro.querySelector('input[type="radio"][value="no"]');
  const aviso = cobro.querySelector("[data-cobro-solo-sin-confirmar]");
  const estado = form.querySelector('select[name$="estado"]');
  const precio = form.querySelector('input[name$="precio"]');
  const etiqueta = radioSi && radioSi.parentElement.querySelector("span");
  // Región viva (visually-hidden): anuncia el nuevo monto y el cambio
  // automático a "Sin cobrar" a los lectores de pantalla.
  const anuncio = cobro.querySelector("[data-cobro-anuncio]");
  let esperaAnuncio = null;
  const anunciar = (texto, demora) => {
    if (!anuncio) {
      return;
    }
    window.clearTimeout(esperaAnuncio);
    esperaAnuncio = window.setTimeout(() => {
      anuncio.textContent = texto;
    }, demora || 0);
  };

  const formatoPesos = (monto) => {
    const centavos = Math.round(monto * 100);
    const entero = Math.floor(centavos / 100);
    const resto = centavos % 100;
    const miles = String(entero).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    return "$ " + miles + (resto ? "," + String(resto).padStart(2, "0") : "");
  };

  const montoACobrar = (valor) => {
    const p = Number.isFinite(valor) && valor > 0 ? valor : 0;
    const fijo = parseFloat(cobro.dataset.cobroFijo);
    const porcentaje = parseFloat(cobro.dataset.cobroPorcentaje);
    let monto = null;
    switch (cobro.dataset.cobroModo) {
      case "sena_fija":
        if (Number.isFinite(fijo)) {
          monto = p > 0 ? Math.min(fijo, p) : fijo;
        }
        break;
      case "sena_porcentaje":
        if (Number.isFinite(porcentaje)) {
          monto = (p * porcentaje) / 100;
        }
        break;
      case "total":
        monto = p;
        break;
      default:
        return undefined;
    }
    if (monto === null) {
      return null;
    }
    monto = Math.round(monto * 100) / 100;
    // Fuera de rango (el servidor rechaza más de 10 dígitos): sin monto.
    return monto > 0 && monto < 1e10 ? monto : null;
  };

  // Sin data-cobro-modo (el turno ya tiene un pago con el monto fijado, o
  // no se puede cobrar) la etiqueta del servidor no se toca.
  const actualizarMonto = (alTipear) => {
    if (!etiqueta || !precio || !cobro.dataset.cobroModo) {
      return;
    }
    const monto = montoACobrar(parseFloat(precio.value));
    if (monto === undefined) {
      return;
    }
    const texto =
      monto === null
        ? "Cobrar para confirmar (según el precio del turno)"
        : "Cobrar para confirmar (" + formatoPesos(monto) + ")";
    if (texto === etiqueta.textContent) {
      return;
    }
    etiqueta.textContent = texto;
    if (alTipear) {
      anunciar(
        monto === null
          ? "Cobrar para confirmar: el monto depende del precio del turno."
          : "Cobrar para confirmar: " + formatoPesos(monto) + ".",
        800
      );
    }
  };

  const actualizarEstado = (alCambiar) => {
    if (!estado) {
      return;
    }
    const sinConfirmar = estado.value === "pendiente";
    if (aviso) {
      aviso.hidden = sinConfirmar;
    }
    if (alCambiar && !sinConfirmar && radioSi && radioSi.checked && radioNo) {
      radioNo.checked = true;
      anunciar(
        'Cobro: se cambió a "Sin cobrar". El cobro para confirmar solo aplica a turnos "Sin confirmar".'
      );
    }
  };

  if (precio) {
    precio.addEventListener("input", () => actualizarMonto(true));
  }
  if (estado) {
    estado.addEventListener("change", () => actualizarEstado(true));
  }
  actualizarMonto(false);
  actualizarEstado(false);
});

// ---------------------------------------------------------------------------
// Errores y ayudas de campo accesibles: cada .field-error[data-para="id"] y
// .field-help[data-para="id"] se vincula a su input con aria-describedby (y
// los errores, además, con aria-invalid). Si el id no existe (grupo de
// radios: id_x_0, id_x_1…), se aplica a cada opción del grupo.
// ---------------------------------------------------------------------------
document.querySelectorAll(".field-error[data-para], .field-help[data-para]").forEach((nota) => {
  const id = nota.dataset.para;
  if (!id || !nota.id) {
    return;
  }
  const esError = nota.classList.contains("field-error");
  const unico = document.getElementById(id);
  const destinos = unico
    ? [unico]
    : Array.from(document.querySelectorAll(`[id^="${CSS.escape(id)}_"]`)).filter((el) =>
        el.matches("input, select, textarea")
      );
  destinos.forEach((campo) => {
    // Django agrega solo "id_x_helptext id_x_error"; acá los ids son
    // "-ayuda"/"-error", así que se descartan las referencias que no existen.
    const actuales = (campo.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((ref) => ref && document.getElementById(ref));
    if (!actuales.includes(nota.id)) {
      actuales.push(nota.id);
    }
    campo.setAttribute("aria-describedby", actuales.join(" "));
    if (esError) {
      campo.setAttribute("aria-invalid", "true");
    }
  });
});

// ---------------------------------------------------------------------------
// Formulario que volvió con errores: si solo hay errores por campo, se agrega
// arriba un resumen "Revisá los campos marcados". El foco va al resumen (o,
// si no hay, al primer campo inválido) para que se lea primero.
// ---------------------------------------------------------------------------
(() => {
  const erroresCampo = Array.from(document.querySelectorAll(".field-error"));
  let resumen = document.querySelector(".form-errors");
  if (!resumen && erroresCampo.length) {
    const form = erroresCampo[0].closest("form");
    if (form) {
      resumen = document.createElement("div");
      resumen.className = "form-errors";
      resumen.setAttribute("role", "alert");
      const icono = document.createElement("span");
      icono.setAttribute("aria-hidden", "true");
      icono.textContent = "⚠ ";
      resumen.append(icono, "Revisá los campos marcados.");
      const primero = Array.from(form.children).find(
        (hijo) => !(hijo.matches("input[type=hidden]"))
      );
      form.insertBefore(resumen, primero || null);
    }
  }
  const destino = resumen || document.querySelector('[aria-invalid="true"]');
  if (!destino) {
    return;
  }
  if (destino === resumen && !resumen.hasAttribute("tabindex")) {
    resumen.tabIndex = -1;
  }
  destino.focus();
})();

// ---------------------------------------------------------------------------
// Menú "Más opciones" (<details class="menu-acciones">). Sin JS funciona
// igual; con JS se cierra con Escape, al hacer click afuera y al abrir otro.
// ---------------------------------------------------------------------------
const menusAcciones = Array.from(document.querySelectorAll("details.menu-acciones"));
if (menusAcciones.length) {
  menusAcciones.forEach((menu) => {
    menu.addEventListener("toggle", () => {
      if (menu.open) {
        menusAcciones.forEach((otro) => {
          if (otro !== menu) {
            otro.open = false;
          }
        });
      }
    });
    menu.addEventListener("keydown", (evento) => {
      if (evento.key === "Escape" && menu.open) {
        evento.preventDefault();
        menu.open = false;
        menu.querySelector("summary").focus();
      }
    });
  });
  document.addEventListener("click", (evento) => {
    menusAcciones.forEach((menu) => {
      if (menu.open && !menu.contains(evento.target)) {
        menu.open = false;
      }
    });
  });
}

// ---------------------------------------------------------------------------
// Tabla "Todos los turnos": "Ver más" abre los datos de cada turno y las
// casillas permiten borrar varios a la vez. Sin JS el detalle queda visible
// y el botón "Borrar elegidos" igual funciona (el servidor valida todo).
// ---------------------------------------------------------------------------
(function tablaTurnos() {
  const filas = Array.from(document.querySelectorAll("[data-turno-fila]"));
  if (!filas.length) {
    return;
  }

  filas.forEach((fila) => {
    const boton = fila.querySelector("[data-boton-detalle]");
    const detalle = fila.querySelector("[data-detalle]");
    const texto = fila.querySelector("[data-texto-detalle]");
    if (!boton || !detalle) {
      return;
    }
    const abrir = (abierto) => {
      detalle.hidden = !abierto;
      boton.setAttribute("aria-expanded", abierto ? "true" : "false");
      fila.classList.toggle("turno-fila--abierta", abierto);
      if (texto) {
        texto.textContent = abierto ? "Ver menos" : "Ver más";
      }
    };
    abrir(false);
    boton.addEventListener("click", () => abrir(detalle.hidden));
  });

  const form = document.querySelector("[data-form-seleccionados]");
  const casillas = Array.from(document.querySelectorAll("[data-casilla-turno]"));
  const todos = document.querySelector("[data-seleccionar-todos]");
  const contador = document.querySelector("[data-seleccion-contador]");
  const barra = document.querySelector("[data-seleccion-barra]");
  const acciones = document.querySelector("[data-seleccion-acciones]");
  const selectEstado = document.querySelector("[data-estado-seleccionados]");
  const botonEstado = document.querySelector("[data-boton-cambiar-estado]");
  const botonBorrar = document.querySelector("[data-boton-borrar-seleccionados]");
  const botonQuitar = document.querySelector("[data-quitar-seleccion]");
  if (!form || !casillas.length) {
    return;
  }

  const elegidas = () => casillas.filter((c) => c.checked);
  const textoCantidad = (n) => (n === 1 ? "1 turno" : n + " turnos");

  const actualizar = () => {
    const cantidad = elegidas().length;
    casillas.forEach((c) => {
      c.closest("[data-turno-fila]").classList.toggle("turno-fila--elegida", c.checked);
    });
    if (contador) {
      contador.textContent =
        cantidad === 0
          ? "Marcá las casillas para cambiar el estado o borrar varios turnos a la vez."
          : "Elegiste " + textoCantidad(cantidad) + ".";
    }
    if (acciones) {
      acciones.hidden = cantidad === 0;
    }
    if (botonBorrar) {
      botonBorrar.textContent = cantidad > 1 ? "Borrar los " + cantidad + " turnos" : "Borrar el turno";
    }
    if (botonQuitar) {
      botonQuitar.hidden = cantidad === 0;
    }
    if (barra) {
      barra.classList.toggle("seleccion-barra--activa", cantidad > 0);
    }
    if (todos) {
      todos.checked = cantidad === casillas.length;
      todos.indeterminate = cantidad > 0 && cantidad < casillas.length;
    }
  };

  casillas.forEach((c) => c.addEventListener("change", actualizar));
  if (todos) {
    todos.addEventListener("change", () => {
      casillas.forEach((c) => {
        c.checked = todos.checked;
      });
      actualizar();
    });
  }
  if (botonQuitar) {
    botonQuitar.addEventListener("click", () => {
      casillas.forEach((c) => {
        c.checked = false;
      });
      actualizar();
      if (todos) {
        todos.focus();
      }
    });
  }

  const listaTurnos = (lista) => {
    const nombres = lista.slice(0, 5).map((c) => "• " + c.dataset.descripcion);
    if (lista.length > 5) {
      nombres.push("• y " + (lista.length - 5) + " más");
    }
    return nombres.join("\n");
  };

  form.addEventListener("submit", (evento) => {
    const lista = elegidas();
    if (!lista.length) {
      evento.preventDefault();
      return;
    }
    let mensaje;
    if (evento.submitter === botonBorrar) {
      mensaje =
        (lista.length === 1
          ? "¿Borrar definitivamente este turno?"
          : "¿Borrar definitivamente estos " + lista.length + " turnos?") +
        "\n\n" + listaTurnos(lista) +
        "\n\nEsta acción no se puede deshacer. Si el paciente no viene, usá Cancelar o Ausente.";
    } else {
      if (selectEstado && !selectEstado.value) {
        evento.preventDefault();
        selectEstado.focus();
        return;
      }
      const etiqueta = selectEstado.options[selectEstado.selectedIndex].text;
      mensaje =
        "¿Pasar " + textoCantidad(lista.length) + " a \"" + etiqueta + "\"?\n\n" + listaTurnos(lista);
      if (selectEstado.value === "cancelado") {
        mensaje += "\n\nA los pacientes con turnos futuros les llega un mail avisando la cancelación.";
      }
    }
    if (!window.confirm(mensaje)) {
      evento.preventDefault();
    }
  });

  actualizar();
})();

// ---------------------------------------------------------------------------
// Links que abren un panel desplegable (<details id="...">), p. ej.
// "Agregar paciente". Sin JS el link solo baja hasta el panel. El foco va al
// aviso del panel si lo tiene ([data-aviso-panel], p. ej. "llegaste al
// máximo"), para que se lea antes de completar; si no, al primer campo.
// ---------------------------------------------------------------------------
document.querySelectorAll("[data-abrir-panel]").forEach((link) => {
  const panel = document.getElementById(link.dataset.abrirPanel);
  if (!panel || panel.tagName !== "DETAILS") {
    return;
  }
  link.addEventListener("click", (evento) => {
    evento.preventDefault();
    panel.open = true;
    panel.scrollIntoView({ block: "start" });
    const destino =
      panel.querySelector("[data-aviso-panel]") ||
      panel.querySelector("input:not([type=hidden]), select, textarea");
    if (destino) {
      destino.focus({ preventScroll: true });
    }
  });
});

// Barra lateral: en celular/tablet se pliega detrás del botón "Menú", que
// además muestra en qué sección estás. En PC el botón no se ve (CSS).
document.querySelectorAll("[data-sidebar]").forEach((sidebar) => {
  const boton = sidebar.querySelector("[data-sidebar-toggle]");
  if (!boton) {
    return;
  }
  const actual = sidebar.querySelector('[aria-current="page"] .sidebar__texto');
  const etiqueta = sidebar.querySelector("[data-sidebar-actual]");
  if (actual && etiqueta) {
    etiqueta.textContent = actual.textContent;
  }
  boton.hidden = false;

  const fijar = (abierta) => {
    sidebar.classList.toggle("sidebar--abierta", abierta);
    boton.setAttribute("aria-expanded", abierta ? "true" : "false");
  };
  boton.addEventListener("click", () => {
    fijar(boton.getAttribute("aria-expanded") !== "true");
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && boton.getAttribute("aria-expanded") === "true") {
      fijar(false);
      boton.focus();
    }
  });
  // Tocar afuera del menú lo cierra.
  document.addEventListener("click", (event) => {
    if (boton.getAttribute("aria-expanded") === "true" && !sidebar.contains(event.target)) {
      fijar(false);
    }
  });
});
