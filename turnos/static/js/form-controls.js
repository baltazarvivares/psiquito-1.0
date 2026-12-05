document.querySelectorAll("[data-password-toggle]").forEach((toggle) => {
  const input = document.getElementById(toggle.getAttribute("aria-controls"));
  if (!input) {
    return;
  }

  toggle.addEventListener("click", () => {
    const visible = input.type === "password";
    input.type = visible ? "text" : "password";
    toggle.setAttribute("aria-pressed", String(visible));
    toggle.setAttribute(
      "aria-label",
      visible ? toggle.dataset.hideLabel : toggle.dataset.showLabel,
    );
  });
});

const userType = document.querySelector("[data-user-type]");
if (userType) {
  const updateRoleFields = () => {
    document.querySelectorAll("[data-role-field]").forEach((field) => {
      const visible = field.dataset.roleField === userType.value;
      field.hidden = !visible;
      field.querySelector("input").required = visible;
    });
  };

  userType.addEventListener("change", updateRoleFields);
  updateRoleFields();
}
