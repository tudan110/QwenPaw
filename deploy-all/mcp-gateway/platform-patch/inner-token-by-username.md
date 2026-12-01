# 平台改造：inoe-system-auth 增加 `/inner/token-by-username`（交平台团队）

目的：智观后端（受信服务）在外部智能体拿某人的 MCP key 调用时，按**用户名**现签**该用户本人**的平台令牌（权限现查、不碰密码与手机号），平台已有的功能权限 / 设备数据权限 / 资产权限据此按人生效。

智观侧已按本接口实现并在实操环境用替身联调通过（`QWENPAW_MCP_TOKEN_MINT_MODE=inner`）。请求形状：

```
POST http://<inoe-system-auth 集群内地址>:9201/inner/token-by-username?username=<用户名>
from-source: inner
X-Zhiguan-Secret: <共享密钥>
→ {"code":200,"data":{"access_token":"<JWT>","expires_in":720}}   // 与 /auth/login 相同
→ {"code":500,"msg":"<拒绝原因>"}                                   // 用户不存在/停用/冻结等（超管可以签，11-27 定）
```

## 1. SysLoginService 新增方法

```java
/**
 * 受信后端委托签发：按用户名取本人 LoginUser（角色/权限/数据规则/资源授权/租户均现查）。
 * 与正常登录相同的状态校验。超管也可以签（2026-11-27 产品定）；完整实现以平台团队交付的 ZhiguanInnerController.java 为准（交付包 1-inoe-system（平台团队）/代码/）。
 */
public LoginUser loginByUsernameForDelegation(String username) {
    if (StringUtils.isEmpty(username)) {
        throw new ServiceException("用户名不能为空");
    }
    R<LoginUser> userResult = remoteUserService.getUserInfo(username, SecurityConstants.INNER);
    if (userResult == null || R.FAIL == userResult.getCode() || userResult.getData() == null) {
        throw new ServiceException("用户不存在：" + username);
    }
    LoginUser loginUser = userResult.getData();
    SysUser user = loginUser.getSysUser();
    if (UserStatus.DELETED.getCode().equals(user.getDelFlag())) {
        throw new ServiceException("账号已删除");
    }
    if (UserStatus.DISABLE.getCode().equals(user.getStatus())) {
        throw new ServiceException("账号已停用");
    }
    if (UserStatus.FROZEN.getCode().equals(user.getStatus())) {
        throw new ServiceException("账号已冻结");
    }
    if (UserStatus.CANCELLED.getCode().equals(user.getStatus())) {
        throw new ServiceException("账号已注销");
    }
    recordLogininfor(username, Constants.LOGIN_SUCCESS, "智观 MCP 委托签发");
    return loginUser;
}
```

## 2. TokenController 新增接口

```java
// 新增 import
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import org.springframework.web.bind.annotation.RequestHeader;
import cn.chinatelecom.cnos.common.security.annotation.InnerAuth;

/** 智观后端共享密钥（Nacos 配置，建议 ENC(...) 加密）；为空时接口一律拒绝。 */
@Value("${zhiguan.inner-token.secret:}")
private String zhiguanInnerSecret;

@InnerAuth
@PostMapping("/inner/token-by-username")
public R<?> innerTokenByUsername(@RequestParam("username") String username,
                                 @RequestHeader(value = "X-Zhiguan-Secret", required = false) String secret) {
    if (StringUtils.isEmpty(zhiguanInnerSecret) || secret == null
        || !MessageDigest.isEqual(zhiguanInnerSecret.getBytes(StandardCharsets.UTF_8),
                                  secret.getBytes(StandardCharsets.UTF_8))) {
        log.warn("[inner-token] 拒绝：共享密钥不匹配 username={}", username);
        return R.fail(403, "forbidden");
    }
    try {
        LoginUser loginUser = sysLoginService.loginByUsernameForDelegation(username);
        Map<String, Object> token = tokenService.createToken(loginUser);
        log.info("[inner-token] 签发 username={} userId={}", username, loginUser.getUserid());
        return R.ok(token);
    } catch (ServiceException e) {
        log.warn("[inner-token] 拒绝 username={} reason={}", username, e.getMessage());
        return R.fail(e.getMessage());
    }
}
```

`@InnerAuth` 只认 `from-source: inner`；网关 `AuthFilter` 对非放行路径会清掉该头（`AuthFilter.java:75`），已核对放行名单里没有 `/auth/inner/**`，从 30080 打不进来。**请勿把 `/auth/inner/**` 加进放行名单**（放行路径不清该头，见源码核实文档 3.2 第 8 条）。

## 2b. 账号状态接口（"停用即刻生效"用，auth 服务）

智观对每次外部 MCP 调用都先查 key 主人的账号状态（1 秒内合并），停用 / 删除 / 冻结立即拒绝。同一共享密钥保护：

```java
@InnerAuth
@GetMapping("/inner/user-status")
public R<?> innerUserStatus(@RequestParam("username") String username,
                            @RequestHeader(value = "X-Zhiguan-Secret", required = false) String secret) {
    if (StringUtils.isEmpty(zhiguanInnerSecret) || secret == null
        || !MessageDigest.isEqual(zhiguanInnerSecret.getBytes(StandardCharsets.UTF_8),
                                  secret.getBytes(StandardCharsets.UTF_8))) {
        return R.fail(403, "forbidden");
    }
    R<LoginUser> r = remoteUserService.getUserInfo(username, SecurityConstants.INNER);
    if (r == null || R.FAIL == r.getCode() || r.getData() == null) {
        return R.fail("用户不存在");
    }
    SysUser u = r.getData().getSysUser();
    Map<String, Object> data = new HashMap<>();
    data.put("userId", u.getUserId());
    data.put("status", u.getStatus());     // "0" 正常；其它（停用/冻结/注销）一律视为不可用
    data.put("delFlag", u.getDelFlag());   // "0" 存在
    return R.ok(data);
}
```

（`getUserInfo` 会顺带组装权限，较重；平台可换成只查 `sys_user` 的轻量查询。）

## 2c. 停用 / 删除 / 冻结账号时踢掉其在线会话（admin 服务，建议必做）

已核对源码：`SysUserServiceImpl.updateUserStatus` 只改库（`userMapper.updateUser`），`deleteUserById(s)` 只删库，**都不清 Redis 里的登录会话**——被停用的人手里的令牌在 30081 上照样能用到过期（最长 12 小时），30083 和内部 MCP 也一样。补上：

```java
@Autowired
private RedisService redisService;

/** 删除该用户所有在线会话（与「在线用户 → 强退」同一机制）。 */
private void kickUserSessions(Long userId) {
    Collection<String> keys = redisService.keys(CacheConstants.LOGIN_TOKEN_KEY + "*");
    for (String key : keys) {
        LoginUser online = redisService.getCacheObject(key);
        if (online != null && userId.equals(online.getUserid())) {
            redisService.deleteObject(key);
        }
    }
}
```

在 `updateUserStatus`（新状态不是 "0" 时）、`deleteUserById`、`deleteUserByIds`（逐个）、`freezeUser` 末尾调用。用户量大时把 `keys` 换成 `SCAN`，或登录时维护"userId → 会话"的索引集合。绑定该用户的长期令牌（`sys_token`）也应一并失效。

配合智观侧：30083 每个请求都向平台核对令牌（15 秒校验缓存）、内部 MCP 调用核对令牌与账号状态（5 秒 / 1 秒），平台踢掉会话后各处在秒级内失效。

## 3. 部署侧

1. Nacos `inoe-system-auth-*.yml` 增加 `zhiguan.inner-token.secret: <与智观 QWENPAW_MCP_AUTH_INNER_SECRET 相同>`。
2. auth 服务目前没有 k8s Service（只靠 Nacos 发现），智观要集群内直连，需加一个 ClusterIP Service（见 `../manifests/inoe-system-auth-inner-svc.yaml`，端口 9201）。
3. 智观侧配置：`QWENPAW_MCP_TOKEN_MINT_MODE=inner`、`QWENPAW_MCP_AUTH_INNER_URL=http://inoe-system-auth-inner.cnos-iomp.svc.cluster.local:9201`、`QWENPAW_MCP_AUTH_INNER_SECRET=<同上>`。

## 4. 待平台确认

- `inoe-common-security` 的 `InnerAuthAspect` 在 auth 服务里是否生效（admin 已在用 `@InnerAuth`，auth 依赖了同一模块）。
- `R.fail(int, String)` 签名与 `UserStatus.FROZEN / CANCELLED` 枚举在当前公共库里存在（登录代码的注释段里用过）。
- `createToken` 每签一次建一个 12 小时 Redis 会话；智观侧按人缓存（默认 30 分钟）并在轮换时调 `DELETE /logout` 登出旧令牌，平台无需另做处理。
