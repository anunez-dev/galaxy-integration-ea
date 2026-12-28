![EA app para GOG Galaxy](.github/banner.svg)

<div align="center">

Tu biblioteca de la EA app en GOG Galaxy 2.1 o posterior.

[![Descargar la última versión](https://img.shields.io/github/v/release/anunez-dev/galaxy-integration-ea?style=for-the-badge&label=Descargar&color=d13438)](https://github.com/anunez-dev/galaxy-integration-ea/releases/latest)

![Windows](https://img.shields.io/badge/Windows-64%20bits-444?style=flat-square)

</div>

## Qué hace

- Muestra tus juegos, con los logros y el tiempo de juego.
- Detecta los juegos instalados y cuál está abierto.
- Abre los juegos a través de la EA app.

## Qué mejora

Versión no oficial, basada en la [2.0.7 de melcom](https://github.com/melcom-creations/galaxy-integration-ea):

- Instalar abre la página del juego en la EA app, en lugar de un error.
- Un corte de red ya no cierra la sesión.
- Las compras nuevas aparecen sin esperar.
- Las carpetas sobrantes no cuentan como juegos instalados.
- La sincronización con GOG no se bloquea si no tienes suscripción.

La lista completa está en [CHANGELOG.md](CHANGELOG.md).

## Instalar

1. Cierra GOG Galaxy, también en la bandeja del sistema.
2. Descarga el ZIP y extráelo entero.
3. Abre `Instalar.cmd`. La versión anterior se guarda en Documentos.
4. Abre la EA app y después GOG Galaxy, conecta la integración y sincroniza.

<details>
<summary>Instalar a mano</summary>

En lugar del paso 3, copia la carpeta del plugin que hay en el ZIP a esta ruta, sustituyendo la anterior:

```text
%localappdata%\GOG.com\Galaxy\plugins\installed\origin_7f53219b-4e2b-4591-9f4f-dfc5f4ba9eb0
```

No dejes copias dentro de `installed`: Galaxy carga todas las carpetas que encuentra.

</details>

> [!NOTE]
> La EA app no permite empezar una descarga desde fuera: usa el botón de descarga de la página que se abre. EA Play está desactivado.


## Si algo falla

Reinicia la EA app y GOG Galaxy, y sincroniza una vez. El registro del plugin puede contener datos de tu cuenta, así que revísalo antes de compartirlo:

```text
%programdata%\GOG.com\Galaxy\logs\plugin-origin-7f53219b-4e2b-4591-9f4f-dfc5f4ba9eb0.log
```

## Créditos

Integración original: [Friends of Galaxy](https://github.com/FriendsOfGalaxy/galaxy-integration-origin). Firma del dispositivo inspirada en la de [BellezaEmporium](https://github.com/BellezaEmporium/galaxy-integration-ead). Adaptación a 64 bits y mantenimiento: [melcom](https://github.com/melcom-creations), a quien puedes [invitar a un café](https://paypal.me/melcom2630).

Proyecto sin relación con GOG ni con Electronic Arts. El proyecto original no indica licencia: los derechos del código son de sus autores.
