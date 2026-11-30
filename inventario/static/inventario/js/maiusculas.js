// Texto em maiúsculas, na hora, nos campos marcados com data-maiusculas.
// Vale para digitar, colar e arrastar. O servidor converte de novo ao salvar.
(function () {
    function converte(campo) {
        var maiusculo = campo.value.toUpperCase();
        if (maiusculo === campo.value) return;
        // Trocar o valor joga o cursor para o fim: guarda onde ele estava.
        var inicio = campo.value.slice(0, campo.selectionStart).toUpperCase().length;
        var fim = campo.value.slice(0, campo.selectionEnd).toUpperCase().length;
        campo.value = maiusculo;
        campo.setSelectionRange(inicio, fim);
    }

    document.addEventListener("input", function (evento) {
        // No meio de um acento (´ + a) ou do teclado do celular, mexer no
        // valor embaralha o texto: espera o compositionend.
        if (evento.isComposing) return;
        if (evento.target.matches("[data-maiusculas]")) converte(evento.target);
    });
    document.addEventListener("compositionend", function (evento) {
        if (evento.target.matches("[data-maiusculas]")) converte(evento.target);
    });
})();
