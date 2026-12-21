(async () => {
 const scope=document.documentElement.dataset.crmUserScope;
 let theme=window.localStorage.getItem(`wbcrm.scope.${scope}.wbcrm.theme`) || "light";
 if (["dota","elden"].includes(theme)) {
   if (document.documentElement.dataset.ownerThemes !== "yes") theme='light';
 }
 document.documentElement.dataset.theme=['light','dark','dota','elden','line','lilac','berry'].includes(theme)?theme:'light';
})();

