/** Real user navigation shared by browser suites; never changes application state directly. */
async function profileAction(page,action){
 if(action==='Выйти'){await page.getByRole('button',{name:'Меню профиля',exact:true}).click();await page.getByRole('menuitem',{name:'Выйти',exact:true}).click();return;}
 if(action==='Обновить профиль'){
  const refresh=page.getByRole('button',{name:action,exact:true});
  if(await refresh.isVisible()){await refresh.click();return;}
  try{
   await page.getByRole('button',{name:'Меню профиля',exact:true}).click({timeout:2000});
   await page.getByRole('menuitem',{name:'Мой профиль',exact:true}).click({timeout:2000});
   await page.getByText('Диагностика профиля',{exact:true}).click({timeout:2000});
   await refresh.click({timeout:2000});
  }catch(error){
   // Revocation may replace the authenticated header between clicks. Exercise the
   // public Refresh action instead; callers still assert HTTP401 and an empty mail UI.
   if(!await page.getByRole('link',{name:/^Войти(?: через Keycloak)?$/}).isVisible())throw error;
   await refresh.click();
  }
  return;
 }
 await page.getByRole('button',{name:'Меню профиля',exact:true}).click();await page.getByRole('menuitem',{name:'Безопасность',exact:true}).click();if(action==='Отозвать все мои сессии')page.once('dialog',dialog=>dialog.accept());await page.getByRole('button',{name:action,exact:true}).click();
}
async function recovery(page,enable=true){await page.getByRole('button',{name:'Настройки',exact:true}).click();await page.getByRole('button',{name:'Данные и восстановление',exact:true}).click();await page.getByRole('button',{name:enable?'Включить восстановление на этом браузере':'Не включать восстановление',exact:true}).click();await page.getByRole('button',{name:'Закрыть настройки',exact:true}).click();}
async function management(page,replace=false){await page.getByRole('button',{name:'Управление',exact:true}).click();if(replace)await page.getByRole('button',{name:'Изменить пароль приложения',exact:true}).click();}
async function deleteDraft(page){await page.getByRole('button',{name:'Меню черновика',exact:true}).click();await page.getByRole('menuitem',{name:'Удалить черновик',exact:true}).click();}
async function accountAccess(page){
 const email=(await page.getByRole('combobox',{name:'Почтовый аккаунт',exact:true}).locator('option:checked').textContent()).split(' · ')[0];
 await page.getByRole('button',{name:'Настройки',exact:true}).click();
 await page.getByRole('button',{name:'Почтовые аккаунты',exact:true}).click();
 await page.locator('.account-setting-row').filter({hasText:email}).click();
 await page.getByRole('button',{name:'Разрешения',exact:true}).click();
}
module.exports={deleteDraft,profileAction,recovery,management,accountAccess};
