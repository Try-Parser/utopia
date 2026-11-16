/* Local presentation routing only. This never starts or modifies provider work. */
(function(root,factory){const value=factory();if(typeof module==='object'&&module.exports)module.exports=value;else root.OfficeDepartments=value;})(typeof window==='object'?window:globalThis,()=>{
  'use strict';
  const roles=['planner','designer','builder','reviewer','qa','security'];
  const direct={planning:'planner',designing:'designer',coding:'builder',reviewing:'reviewer',testing:'qa',auditing:'security',coordination:'planner'};
  function classify(actor){
    const original=Object.hasOwn(actor,'reportedRole')?actor.reportedRole:actor.role,reportedRole=roles.includes(original)?original:null;
    if(actor.npc)return {role:null,reportedRole:null,reason:'standby'};
    if(!actor.working)return {role:reportedRole,reportedRole,reason:reportedRole?'reported-specialist':'no-current-work'};
    if(Object.hasOwn(direct,actor.action))return {role:direct[actor.action],reportedRole,reason:'reported-action'};
    if(actor.action==='research'&&actor.role==='planner')return {role:'planner',reportedRole,reason:'planning-activity'};
    // Read the latest reported operation, never filenames or the whole task's
    // history. Editing a test file does not mean a test suite is running.
    const operation=String(actor.recentEvents?.at(-1)?.label||actor.activity||'').slice(0,400);
    const command=operation.replace(/^\s*(?:Running|Executing|Command|Terminal|Tool|Shell)\b(?:\s+command)?[\s:\u00b7-]*/i,'').replace(/^[\s`"']+/,'');
    let role=null;
    if(!actor.action||['command','tool'].includes(actor.action)){
      if(/^(?:npm|pnpm|yarn)\s+audit\b|^(?:semgrep|trivy|gitleaks|bandit)(?=\s|$)/i.test(command)||/^(?:security|vulnerability|dependency)\s+(?:scan|audit)\b/i.test(operation))role='security';
      else if(/^(?:pytest|jest|vitest|mocha)(?=\s|$)|^(?:npx\s+)?(?:playwright|go|cargo)\s+test\b|^python(?:3)?\s+-m\s+(?:unittest|pytest)\b|^(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:test|lint|typecheck)(?=\s|:|$)|^mvn\b[^\n]*\b(?:test|verify)\b/i.test(command)||/^running\s+(?:the\s+)?(?:tests|test suite)\b/i.test(operation))role='qa';
      else if(/\breviewing\s+(?:(?:a|the)\s+)?(?:pull request|PR\b|code\b)|\bcode review\s+(?:in progress|started)\b/i.test(operation))role='reviewer';
      else if(/\b(?:designing|creating)\s+(?:(?:a|the)\s+)?(?:wireframes?|mockups?|design system)\b/i.test(operation))role='designer';
    }
    if(role)return {role,reportedRole,reason:'reported-operation'};
    if(reportedRole)return {role:reportedRole,reportedRole,reason:'reported-specialist'};
    if(['research','coordination','reporting'].includes(actor.action))return {role:'planner',reportedRole,reason:'planning-activity'};
    return {role:'builder',reportedRole,reason:'general-engineering'};
  }
  return {classify};
});
