# Publicação do DDS no Git

Quando o usuário pedir para subir alterações ao Git, use `subir.bat` na raiz do
projeto. Em outros sistemas, use `python app/ferramentas/publicacao/publicar_git.py`. O lote testa,
versiona, faz o commit e envia a branch e a tag juntos. Evite `git push` direto
e `fleet --update` nesse fluxo.

Confira a seleção existente e prepare com `git add -- <arquivos>` apenas o que
pertence ao pedido, inclusive arquivos novos. Preserve alterações alheias.
Use uma descrição comum para correções, `feat: ...` para novos recursos
compatíveis e `feat!: ...` para mudanças incompatíveis. Confira a previsão com
`.\subir.bat --simular "mensagem"` e publique com `.\subir.bat "mensagem"`.
Se o envio tiver sido interrompido, confira o commit pendente antes de usar
`.\subir.bat --retomar`.
